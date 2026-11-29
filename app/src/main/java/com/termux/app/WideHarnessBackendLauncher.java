package com.termux.app;

import android.content.Context;
import android.content.res.AssetManager;
import android.system.ErrnoException;

import com.termux.shared.termux.TermuxConstants;
import com.termux.shared.termux.shell.command.environment.TermuxShellEnvironment;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.util.Map;

final class WideHarnessBackendLauncher {
    private static final String ASSET_DIR = "wideharness_backend";
    private static final String REQUIREMENTS = "requirements.txt";
    private static final String SETUP_ATTEMPT = "wideharness_backend_setup_attempted";

    static synchronized Process start(Context context, boolean reinstallDependencies) throws IOException {
        File python = new File(TermuxConstants.TERMUX_PREFIX_DIR_PATH, "bin/python");
        File backend = new File(context.getCodeCacheDir(), ASSET_DIR);
        copyAssets(context.getAssets(), ASSET_DIR, backend);
        File appData = context.getNoBackupFilesDir();
        File dependencies = new File(appData, ASSET_DIR);
        // Record the attempt before provisioning so a failure or process exit does not retry on launch.
        boolean firstAttempt = new File(appData, SETUP_ATTEMPT).createNewFile();
        if (reinstallDependencies || (firstAttempt && !new File(dependencies, REQUIREMENTS).isFile())) {
            installDependencies(context, python, dependencies, new File(backend, REQUIREMENTS));
        }

        ProcessBuilder worker = command(context, python.getPath(), "-B", "-s", "-m", "wideharness.termux_worker")
            .redirectError(new File("/dev/null"));
        worker.environment().put("PYTHONPATH", backend.getPath() + File.pathSeparator + dependencies.getPath());
        worker.environment().put("WIDEHARNESS_DATABASE",
            new File(appData, "conversations.sqlite3").getAbsolutePath());
        return worker.start();
    }

    private static void installDependencies(Context context, File python, File dependencies, File requirements) throws IOException {
        try {
            TermuxInstaller.ensureBootstrap(context);
        } catch (ErrnoException error) {
            throw new IOException("Termux 初始化失败：" + error.getMessage(), error);
        }
        ensureDirectory(new File(TermuxConstants.TERMUX_HOME_DIR_PATH));

        if (!python.canExecute() || runCommand(command(context, python.getPath(), "-B", "-s", "-c", "import pip; from PIL import Image")) != null) {
            String apt = new File(TermuxConstants.TERMUX_PREFIX_DIR_PATH, "bin/apt-get").getPath();
            requireSuccess("更新 Termux 软件源失败", command(context, apt, "-o", "Acquire::https::Timeout=30",
                "-o", "APT::Update::Error-Mode=any", "update"));
            requireSuccess("安装 Python 失败", command(context, apt, "-o", "Acquire::https::Timeout=30",
                "-o", "DPkg::Lock::Timeout=60", "-o", "Dpkg::Options::=--force-confold", "-y", "install",
                "python", "python-pip", "python-pillow"));
        }
        ensureDirectory(dependencies);
        requireSuccess("安装聊天后端依赖失败", command(context, python.getPath(), "-B", "-s", "-m", "pip",
            "--isolated", "--disable-pip-version-check", "--no-input", "--timeout", "30", "install", "--upgrade",
            "--target", dependencies.getPath(), "-r", requirements.getPath()));
    }

    private static ProcessBuilder command(Context context, String... arguments) {
        ProcessBuilder command = new ProcessBuilder(arguments).directory(new File(TermuxConstants.TERMUX_HOME_DIR_PATH));
        Map<String, String> environment = command.environment();
        environment.putAll(new TermuxShellEnvironment().getEnvironment(context, false));
        environment.remove("PYTHONPATH");
        environment.put("PYTHONSAFEPATH", "1");
        environment.put("DEBIAN_FRONTEND", "noninteractive");
        return command;
    }

    private static void requireSuccess(String step, ProcessBuilder command) throws IOException {
        String failure = runCommand(command);
        if (failure != null) throw new IOException(step + "：\n" + failure);
    }

    private static String runCommand(ProcessBuilder command) throws IOException {
        Process process = command.redirectErrorStream(true).start();
        try {
            process.getOutputStream().close();
            try (InputStream input = process.getInputStream()) {
                byte[] buffer = new byte[4096];
                StringBuilder output = new StringBuilder();
                int size;
                while ((size = input.read(buffer)) != -1) {
                    output.append(new String(buffer, 0, size, StandardCharsets.UTF_8));
                    if (output.length() > 2000) output.delete(0, output.length() - 2000);
                }
                int result = process.waitFor();
                return result == 0 ? null : "退出码 " + result + "\n" + output.toString().trim();
            }
        } catch (InterruptedException error) {
            Thread.currentThread().interrupt();
            throw new IOException("后端安装已中断", error);
        } finally {
            process.destroy();
        }
    }

    private static void ensureDirectory(File directory) throws IOException {
        if (!directory.isDirectory() && !directory.mkdirs()) throw new IOException("无法创建目录：" + directory);
    }

    private static void copyAssets(AssetManager assets, String path, File destination) throws IOException {
        String[] children = assets.list(path);
        if (children != null && children.length > 0) {
            ensureDirectory(destination);
            for (String child : children) copyAssets(assets, path + "/" + child, new File(destination, child));
        } else {
            try (InputStream input = assets.open(path); OutputStream output = new FileOutputStream(destination)) {
                byte[] buffer = new byte[8192];
                int size;
                while ((size = input.read(buffer)) != -1) output.write(buffer, 0, size);
            }
        }
    }
}
