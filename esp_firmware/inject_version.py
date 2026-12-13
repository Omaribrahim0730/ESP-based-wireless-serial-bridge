"""PlatformIO pre-build script: injects FIRMWARE_VERSION from ../VERSION into C++ build flags."""

import os

Import("env")  # type: ignore[name-defined]  # noqa: F821

project_dir = env.subst("$PROJECT_DIR")
version_file = os.path.abspath(os.path.join(project_dir, "..", "VERSION"))

if os.path.isfile(version_file):
    with open(version_file, "r", encoding="utf-8") as f:
        fw_ver = f.read().strip()
    if fw_ver:
        env.Append(CPPDEFINES=[("FIRMWARE_VERSION", env.StringifyMacro(fw_ver))])
        print(f"[VERSION] Injected FIRMWARE_VERSION={fw_ver} from {version_file}")
