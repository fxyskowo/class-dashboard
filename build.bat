@echo off
REM 打包单文件 exe（首次先：uv pip install pyinstaller）
REM 版本号：优先环境变量 BUILD_VERSION，否则用最近 tag，例如 set BUILD_VERSION=v1.3.3
setlocal
if not defined BUILD_VERSION (
  for /f "delims=" %%i in ('git describe --tags --abbrev=0 2^>nul') do set "BUILD_VERSION=%%i"
)
if not exist ".venv\Scripts\python.exe" (
  echo Missing .venv. Run: uv sync --extra files --extra ai --extra ocr --extra qq --extra ops
  pause
  exit /b 1
)
".venv\Scripts\python.exe" scripts\gen_build_info.py || (pause & exit /b 1)
echo Building single-file exe...
".venv\Scripts\pyinstaller.exe" --noconfirm --clean --onefile --windowed --name "班级桌面看板" --icon "icon.ico" ^
  --add-data "web;web" ^
  --collect-all rapidocr_onnxruntime ^
  --hidden-import uvicorn.logging ^
  --hidden-import uvicorn.loops.auto ^
  --hidden-import uvicorn.loops.asyncio ^
  --hidden-import uvicorn.protocols.http.auto ^
  --hidden-import uvicorn.protocols.http.h11_impl ^
  --hidden-import uvicorn.protocols.http.httptools_impl ^
  --hidden-import uvicorn.protocols.websockets.auto ^
  --hidden-import uvicorn.protocols.websockets.websockets_impl ^
  --hidden-import uvicorn.lifespan.on ^
  --hidden-import uvicorn.lifespan.off ^
  launch.pyw
echo.
echo Build done: dist\班级桌面看板.exe
pause
