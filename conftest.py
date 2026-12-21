import sys

# yt-dlp 가 시험 중에 potprovider/plugin 을 읽으면 __pycache__ 가 생겨 번들 검증에서 걸린다.
sys.dont_write_bytecode = True
