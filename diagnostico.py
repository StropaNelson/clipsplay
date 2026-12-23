import sys
import platform
import os

print("=== DIAGNÓSTICO DO IPAD ===")
print("Python:", sys.version)
print("Sistema:", platform.platform())
print("Arquitetura:", platform.machine())
print("Diretório:", os.getcwd())

try:
    import AVFoundation
    print("AVFoundation: DISPONÍVEL")
except ImportError:
    print("AVFoundation: NÃO DISPONÍVEL")

try:
    import cv2
    print("OpenCV:", cv2.__version__)
except ImportError:
    print("OpenCV: NÃO DISPONÍVEL")

try:
    import imageio
    print("ImageIO:", imageio.__version__)
except ImportError:
    print("ImageIO: NÃO DISPONÍVEL")

print("=== FIM ===")
