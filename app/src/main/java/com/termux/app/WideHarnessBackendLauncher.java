package com.termux.app;

import android.content.Context;
import android.content.res.AssetManager;
import android.os.Build;
import android.system.ErrnoException;
import android.system.Os;
import android.system.OsConstants;
import android.util.AtomicFile;
import android.util.Log;

import com.termux.BuildConfig;
import com.termux.shared.termux.TermuxConstants;
import com.termux.shared.termux.shell.command.environment.TermuxShellEnvironment;
import com.wideharness.frontend.BackendStartupException;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileNotFoundException;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.io.UncheckedIOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.LinkOption;
import java.nio.file.Path;
import java.security.DigestInputStream;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.Arrays;
import java.util.HashSet;
import java.util.Iterator;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.FutureTask;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.stream.Stream;
import java.util.zip.ZipEntry;
import java.util.zip.ZipInputStream;

final class WideHarnessBackendLauncher {
    private static final String ASSET_DIR = "wideharness_backend/";
    private static final String RUNTIME = "runtime-";
    private static final int CHECK_OUTPUT_LIMIT = 8192;
    private static final long CHECK_TIMEOUT_SECONDS = 90;
    private static final File DEV_NULL = new File("/dev/null");
    private static Process previousWorker;

    static synchronized Process start(Context context, boolean reinstallDependencies) throws IOException {
        awaitPreviousWorker();
        JSONObject manifest;
        try (InputStream input = context.getAssets().open(ASSET_DIR + "manifest.json")) {
            manifest = new JSONObject(readText(input));
            validateTarget(manifest);
        } catch (IOException | JSONException error) {
            throw new IOException("离线后端制品检查失败：" + error.getMessage(), error);
        }
        try {
            TermuxInstaller.ensureBootstrap(context);
        } catch (IOException | ErrnoException | RuntimeException error) {
            throw new IOException("Termux 初始化失败：" + error.getMessage(), error);
        }

        boolean canReinstall = reinstallDependencies;
        try {
            File appData = context.getNoBackupFilesDir();
            File root = new File(appData, "wideharness-runtime").getCanonicalFile();
            Files.createDirectories(root.toPath());
            AtomicFile active = new AtomicFile(new File(root, "active"));
            String[] installed = null;
            canReinstall = true;
            try {
                installed = readActive(active);
            } catch (IOException error) {
                if (!reinstallDependencies) throw error;
            }
            canReinstall = reinstallDependencies;
            String version = manifest.getString("sha256");
            File previous = installed == null ? null : new File(root, installed[1]);
            removeUnusedRuntimes(root, previous);
            File runtime;
            if (!reinstallDependencies && installed != null && version.equals(installed[0])) {
                runtime = previous;
                canReinstall = true;
                validateRuntime(runtime, manifest.getJSONObject("files"));
                canReinstall = false;
            } else {
                runtime = Files.createTempDirectory(root.toPath(), RUNTIME).toFile();
                try {
                    unpack(context.getAssets(), manifest, runtime);
                    makeRuntimeReadOnly(runtime);
                    requireSuccess(runtimeCommand(context, runtime, manifest, "-m", "wideharness._runtime_check"));
                    writeActive(active, version, runtime.getName());
                } catch (IOException | JSONException | ErrnoException | UncheckedIOException error) {
                    discard(runtime);
                    throw error;
                }
            }

            Process process = runtimeCommand(context, runtime, manifest, "-m", "wideharness.termux_worker")
                .redirectError(DEV_NULL).start();
            previousWorker = process;
            removeUnusedRuntimes(root, runtime);
            return process;
        } catch (IOException | JSONException | ErrnoException | UncheckedIOException error) {
            throw new BackendStartupException("离线后端准备失败：" + error.getMessage(), canReinstall, error);
        }
    }

    private static void awaitPreviousWorker() throws IOException {
        if (previousWorker == null) return;
        try {
            if (!previousWorker.waitFor(5, TimeUnit.SECONDS)) {
                throw new IOException("旧 Termux 后端进程尚未退出，请重试启动");
            }
            previousWorker = null;
        } catch (InterruptedException error) {
            Thread.currentThread().interrupt();
            throw new IOException("等待旧 Termux 后端退出时中断", error);
        }
    }

    private static void validateTarget(JSONObject manifest) throws IOException, JSONException {
        if (manifest.getInt("schema") != 1 || !manifest.getString("sha256").matches("[0-9a-f]{64}") ||
            !BuildConfig.TERMUX_PACKAGE_VARIANT.equals(manifest.getString("variant"))) {
            throw new IOException("后端制品与已安装应用不匹配");
        }
        long pageSize = Os.sysconf(OsConstants._SC_PAGESIZE);
        if (!Arrays.asList(Build.SUPPORTED_ABIS).contains(manifest.getString("abi")) ||
            Build.VERSION.SDK_INT < manifest.getInt("minSdk") ||
            pageSize <= 0 || pageSize > manifest.getInt("maxPageSize")) {
            throw new IOException("设备的 ABI、Android 版本或内存页大小不受此后端制品支持");
        }
    }

    private static String[] readActive(AtomicFile active) throws IOException {
        try {
            String[] value = new String(active.readFully(), StandardCharsets.UTF_8).split("\n", -1);
            if (value.length == 2 && value[0].matches("[0-9a-f]{64}") && value[1].matches("runtime-[0-9]+")) {
                return value;
            }
            throw new IOException("后端安装记录无效");
        } catch (FileNotFoundException missing) {
            return null;
        }
    }

    private static void writeActive(AtomicFile active, String version, String name) throws IOException {
        FileOutputStream output = active.startWrite();
        try {
            output.write((version + "\n" + name).getBytes(StandardCharsets.UTF_8));
            active.finishWrite(output);
        } catch (IOException error) {
            active.failWrite(output);
            throw error;
        }
        String[] installed = readActive(active);
        if (installed == null || !version.equals(installed[0]) || !name.equals(installed[1])) {
            throw new IOException("无法确认后端安装记录已写入");
        }
    }

    private static void unpack(AssetManager assets, JSONObject manifest, File root)
        throws IOException, JSONException {
        JSONObject files = manifest.getJSONObject("files");
        Set<String> extracted = new HashSet<>();
        MessageDigest archiveDigest = sha256();
        byte[] buffer = new byte[32768];
        try (DigestInputStream source = new DigestInputStream(assets.open(ASSET_DIR + "runtime.zip"), archiveDigest);
             ZipInputStream zip = new ZipInputStream(source)) {
            ZipEntry entry;
            while ((entry = zip.getNextEntry()) != null) {
                String name = entry.getName();
                JSONArray expected = files.optJSONArray(name);
                if (entry.isDirectory() || expected == null || !extracted.add(name)) {
                    throw new IOException("后端制品含意外文件：" + name);
                }
                File target = runtimeFile(root, name);
                Files.createDirectories(target.getParentFile().toPath());
                try (OutputStream output = new FileOutputStream(target)) {
                    verifyFile(name, expected, zip, output, buffer);
                }
            }
            while (source.read(buffer) != -1) {
                // ZipInputStream stops before the end of the central directory.
            }
        }
        if (extracted.size() != files.length() || !matches(archiveDigest, manifest.getString("sha256"))) {
            throw new IOException("后端制品缺件或摘要不匹配");
        }
    }

    private static void makeRuntimeReadOnly(File root) throws IOException, ErrnoException {
        Path python = runtimeFile(root, "python").toPath();
        try (Stream<Path> paths = Files.walk(root.toPath())) {
            Iterator<Path> iterator = paths.iterator();
            while (iterator.hasNext()) {
                Path path = iterator.next();
                boolean executable = path.equals(python) || Files.isDirectory(path, LinkOption.NOFOLLOW_LINKS);
                Os.chmod(path.toString(), executable ? 0500 : 0400);
            }
        }
    }

    private static void validateRuntime(File root, JSONObject files) throws IOException, JSONException {
        if (!Files.isDirectory(root.toPath(), LinkOption.NOFOLLOW_LINKS) || !runtimeFile(root, "python").canExecute()) {
            throw new IOException("后端运行时缺失或不可执行，请重新安装依赖");
        }
        byte[] buffer = new byte[32768];
        int count = 0;
        try (Stream<Path> paths = Files.walk(root.toPath())) {
            Iterator<Path> iterator = paths.iterator();
            while (iterator.hasNext()) {
                Path path = iterator.next();
                if (Files.isDirectory(path, LinkOption.NOFOLLOW_LINKS)) continue;
                String name = root.toPath().relativize(path).toString();
                JSONArray expected = files.optJSONArray(name);
                if (expected == null || !Files.isRegularFile(path, LinkOption.NOFOLLOW_LINKS)) {
                    throw new IOException("后端运行时含意外文件，请重新安装依赖：" + name);
                }
                try (InputStream input = Files.newInputStream(path)) {
                    verifyFile(name, expected, input, null, buffer);
                }
                count++;
            }
        }
        if (count != files.length()) throw new IOException("后端运行时缺件，请重新安装依赖");
    }

    private static File runtimeFile(File root, String name) throws IOException {
        File file = new File(root, name);
        if (name.startsWith("/") || !file.toPath().normalize().equals(file.toPath()) ||
            !file.toPath().startsWith(root.toPath()) || name.isEmpty()) {
            throw new IOException("无效的后端制品路径：" + name);
        }
        return file;
    }

    private static void verifyFile(String name, JSONArray expected, InputStream input, OutputStream output, byte[] buffer)
        throws IOException, JSONException {
        MessageDigest digest = sha256();
        long remaining = expected.getLong(0);
        int size;
        while ((size = input.read(buffer)) != -1) {
            remaining -= size;
            if (remaining < 0) break;
            digest.update(buffer, 0, size);
            if (output != null) output.write(buffer, 0, size);
        }
        if (remaining != 0 || !matches(digest, expected.getString(1))) {
            throw new IOException("后端文件校验失败：" + name);
        }
    }

    private static ProcessBuilder runtimeCommand(Context context, File runtime, JSONObject manifest, String... arguments)
        throws IOException, JSONException {
        String[] command = new String[arguments.length + 4];
        command[0] = runtimeFile(runtime, "python").getPath();
        command[1] = "-I";
        command[2] = "-S";
        command[3] = "-B";
        System.arraycopy(arguments, 0, command, 4, arguments.length);
        ProcessBuilder builder = new ProcessBuilder(command).directory(new File(TermuxConstants.TERMUX_HOME_DIR_PATH));
        Map<String, String> environment = builder.environment();
        environment.putAll(new TermuxShellEnvironment().getEnvironment(context, false));
        for (String key : new String[] {"LD_LIBRARY_PATH", "LD_PRELOAD"}) {
            String value = environment.remove(key);
            if (value != null) environment.put("WIDEHARNESS_TERMUX_" + key, value);
        }
        environment.put("SSL_CERT_FILE", runtimeFile(runtime, manifest.getString("caBundle")).getPath());
        environment.put("SSL_CERT_DIR", new File(runtime, "certs").getPath());
        environment.put("OPENSSL_CONF", DEV_NULL.getPath());
        environment.put("OPENSSL_MODULES", new File(runtime, "lib/ossl-modules").getPath());
        environment.put("TERMINFO", new File(runtime, "share/terminfo").getPath());
        environment.put("WIDEHARNESS_PRIVATE_RUNTIME", "1");
        environment.put("WIDEHARNESS_DATABASE", new File(context.getNoBackupFilesDir(), "conversations.sqlite3").getPath());
        return builder;
    }

    private static void requireSuccess(ProcessBuilder command) throws IOException {
        Process process = command.redirectErrorStream(true).start();
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(CHECK_TIMEOUT_SECONDS);
        FutureTask<String> output = new FutureTask<>(() -> readCheckOutput(process.getInputStream()));
        Thread drain = new Thread(output, "WideHarness runtime check output");
        drain.setDaemon(true);
        try {
            drain.start();
            process.getOutputStream().close();
            if (!process.waitFor(deadline - System.nanoTime(), TimeUnit.NANOSECONDS)) {
                throw new IOException("后端运行时检查超时");
            }
            int exitCode = process.exitValue();
            if (exitCode != 0) {
                String detail = output.get(deadline - System.nanoTime(), TimeUnit.NANOSECONDS).trim();
                throw new IOException("后端运行时检查失败（退出码 " + exitCode + "）" +
                    (detail.isEmpty() ? "" : "：\n" + detail));
            }
        } catch (InterruptedException error) {
            Thread.currentThread().interrupt();
            throw new IOException("后端运行时检查已中断", error);
        } catch (ExecutionException | TimeoutException error) {
            throw new IOException("无法读取后端运行时检查输出（退出码 " + process.exitValue() + "）", error);
        } finally {
            process.destroyForcibly();
            output.cancel(true);
        }
    }

    private static String readCheckOutput(InputStream stream) throws IOException {
        // Keep the end of the diagnostic even when the subprocess writes more than the pipe capacity.
        byte[] tail = new byte[CHECK_OUTPUT_LIMIT];
        byte[] buffer = new byte[CHECK_OUTPUT_LIMIT];
        int next = 0;
        int length = 0;
        try (InputStream input = stream) {
            int count;
            while ((count = input.read(buffer)) != -1) {
                int first = Math.min(count, tail.length - next);
                System.arraycopy(buffer, 0, tail, next, first);
                System.arraycopy(buffer, first, tail, 0, count - first);
                next = (next + count) % tail.length;
                length = Math.min(length + count, tail.length);
            }
        }
        int start = (next + tail.length - length) % tail.length;
        int first = Math.min(length, tail.length - start);
        System.arraycopy(tail, start, buffer, 0, first);
        System.arraycopy(tail, 0, buffer, first, length - first);
        return new String(buffer, 0, length, StandardCharsets.UTF_8);
    }

    private static String readText(InputStream input) throws IOException {
        ByteArrayOutputStream output = new ByteArrayOutputStream();
        byte[] buffer = new byte[8192];
        int size;
        while ((size = input.read(buffer)) != -1) output.write(buffer, 0, size);
        return new String(output.toByteArray(), StandardCharsets.UTF_8);
    }

    private static MessageDigest sha256() {
        try {
            return MessageDigest.getInstance("SHA-256");
        } catch (NoSuchAlgorithmException impossible) {
            throw new AssertionError(impossible);
        }
    }

    private static boolean matches(MessageDigest digest, String expected) {
        byte[] bytes = digest.digest();
        if (expected.length() != bytes.length * 2) return false;
        for (int index = 0; index < bytes.length; index++) {
            if ((bytes[index] & 255) != ((Character.digit(expected.charAt(index * 2), 16) << 4) |
                Character.digit(expected.charAt(index * 2 + 1), 16))) return false;
        }
        return true;
    }

    private static void removeUnusedRuntimes(File root, File keep) {
        File[] children = root.listFiles();
        if (children == null) return;
        for (File child : children) {
            if (child.getName().matches("runtime-[0-9]+") && !child.equals(keep)) {
                discard(child);
            }
        }
    }

    private static void discard(File directory) {
        if (Files.isDirectory(directory.toPath(), LinkOption.NOFOLLOW_LINKS)) {
            try (Stream<Path> paths = Files.walk(directory.toPath())) {
                Iterator<Path> directories = paths.filter(path -> Files.isDirectory(path, LinkOption.NOFOLLOW_LINKS))
                    .iterator();
                while (directories.hasNext()) {
                    Os.chmod(directories.next().toString(), 0700);
                }
            } catch (IOException | ErrnoException | UncheckedIOException error) {
                Log.w("WideHarnessBackend", "Could not make the inactive runtime writable for deletion", error);
            }
        }
        com.termux.shared.file.FileUtils.deleteFile("inactive WideHarness runtime", directory.getPath(), true);
    }
}
