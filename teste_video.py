import os
import sys
import platform
import subprocess
from pathlib import Path

EXTENSOES_VIDEO = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"}

print("=== TESTE LOCAL DE VÍDEO ===")
print("Python:", sys.version.replace("\n", " "))
print("Sistema:", platform.system())
print("Plataforma:", platform.platform())
print("Arquitetura:", platform.machine())
print("Diretório:", os.getcwd())
print()

print("--- BIBLIOTECAS E FERRAMENTAS ---")
for nome in ["cv2", "imageio", "imageio_ffmpeg", "av", "numpy"]:
    try:
        modulo = __import__(nome)
        versao = getattr(modulo, "__version__", "versão desconhecida")
        print(f"{nome}: DISPONÍVEL ({versao})")
    except Exception as erro:
        print(f"{nome}: NÃO DISPONÍVEL ({type(erro).__name__})")

try:
    resultado = subprocess.run(
        ["ffmpeg", "-version"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    primeira_linha = resultado.stdout.splitlines()[0] if resultado.stdout else "sem saída"
    print("ffmpeg:", "DISPONÍVEL -", primeira_linha)
except Exception as erro:
    print("ffmpeg: NÃO DISPONÍVEL -", type(erro).__name__, str(erro))

print()
print("--- ARQUIVOS DE VÍDEO ENCONTRADOS ---")
raiz = Path.cwd()
videos = [
    caminho
    for caminho in raiz.rglob("*")
    if caminho.is_file() and caminho.suffix.lower() in EXTENSOES_VIDEO
]

if not videos:
    print("Nenhum vídeo encontrado nesta pasta ou subpastas.")
    print("Coloque um arquivo .mp4 ou .mov ao lado deste script e execute novamente.")
else:
    for indice, video in enumerate(videos[:10], start=1):
        tamanho = video.stat().st_size
        print(f"{indice}. {video}")
        print(f"   Tamanho: {tamanho / (1024 * 1024):.2f} MB")

        try:
            with open(video, "rb") as arquivo:
                inicio = arquivo.read(32)
            print("   Leitura binária: OK")
            print("   Primeiros bytes:", inicio.hex())
        except Exception as erro:
            print("   Leitura binária: FALHOU -", type(erro).__name__, str(erro))

    primeiro_video = videos[0]
    print()
    print("--- TESTE DE ABERTURA DO PRIMEIRO VÍDEO ---")
    print("Arquivo:", primeiro_video)

    try:
        import cv2

        captura = cv2.VideoCapture(str(primeiro_video))
        abriu = captura.isOpened()
        print("OpenCV abriu o vídeo:", "SIM" if abriu else "NÃO")

        if abriu:
            largura = int(captura.get(cv2.CAP_PROP_FRAME_WIDTH))
            altura = int(captura.get(cv2.CAP_PROP_FRAME_HEIGHT))
            fps = captura.get(cv2.CAP_PROP_FPS)
            quadros = int(captura.get(cv2.CAP_PROP_FRAME_COUNT))
            ok, frame = captura.read()
            print(f"   Resolução: {largura}x{altura}")
            print(f"   FPS informado: {fps:.2f}")
            print(f"   Quadros informados: {quadros}")
            print("   Leitura do primeiro quadro:", "OK" if ok and frame is not None else "FALHOU")
        captura.release()
    except Exception as erro:
        print("OpenCV: teste não executado -", type(erro).__name__, str(erro))

    try:
        import imageio.v3 as iio

        metadados = iio.immeta(primeiro_video)
        print("ImageIO metadata: OK")
        print("   Metadados:", metadados)
    except Exception as erro:
        print("ImageIO: teste não executado -", type(erro).__name__, str(erro))

print()
print("=== FIM DO TESTE ===")
