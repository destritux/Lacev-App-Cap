import platform
import subprocess
import sys
from pathlib import Path


def main() -> None:
    print("=== Lacev-App-Cap - Compilador Cross-Platform ===")
    current_os = platform.system()
    print(f"Sistema Operacional: {current_os}")

    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print("Erro: PyInstaller nao esta instalado no ambiente Python atual.")
        sys.exit(1)

    cmd = [sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", "LacevAppCap.spec"]
    print("Executando:", " ".join(cmd))
    res = subprocess.run(cmd)
    if res.returncode != 0:
        sys.exit(res.returncode)

    exe_name = "LacevAppCap.exe" if current_os == "Windows" else "LacevAppCap"
    out_path = Path("dist") / "LacevAppCap" / exe_name
    print(f"Executavel gerado em: {out_path.resolve()}")


if __name__ == "__main__":
    main()
