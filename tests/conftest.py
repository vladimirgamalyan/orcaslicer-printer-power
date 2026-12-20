import sys
from pathlib import Path

# Плагин - одиночный файл, а не пакет: тесты импортируют его из папки plugin/.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))
