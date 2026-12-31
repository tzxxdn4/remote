# -*- mode: python ; coding: utf-8 -*-
# remote_host.exe —— 只被控端（砍掉主控端 cv2 显示窗口依赖，
# 可以省去 cv2 的 GUI/Qt 后端 + ffmpeg）

EXCLUDES = [
    # ============ 科学计算大库 ============
    'pandas', 'scipy', 'matplotlib', 'sympy', 'statsmodels',
    'sklearn', 'tensorflow', 'torch', 'keras',
    # ============ 其他 GUI 框架 ============
    'PyQt5', 'PyQt6', 'PySide2', 'PySide6', 'wx', 'kivy', 'toga', 'dearpygui',
    # ============ 网络库 ============
    'requests', 'urllib3', 'aiohttp', 'httpx', 'websocket', 'websockets',
    'flask', 'django', 'fastapi', 'uvicorn', 'tornado', 'twisted', 'gevent',
    'celery', 'redis', 'pymongo',
    # ============ 数据库 ============
    'sqlalchemy', 'pymysql', 'psycopg2', 'cx_Oracle', 'pyodbc',
    # ============ 图像处理替代库 ============
    'PIL', 'Pillow', 'imageio', 'skimage', 'moviepy',
    'pydub', 'soundfile', 'librosa', 'audioread',
    # ============ OpenCV 用不到的子模块 ============
    'cv2.dnn', 'cv2.ml', 'cv2.text', 'cv2.tracking', 'cv2.face',
    'cv2.saliency', 'cv2.xfeatures2d', 'cv2.videostab',
    'cv2.cuda', 'cv2.ocl', 'cv2.qt', 'cv2.gapi', 'cv2.aruco',
    'cv2.barcode', 'cv2.bgsegm', 'cv2.bioinspired', 'cv2.ccm',
    'cv2.colored_kinfu', 'cv2.datasets', 'cv2.detail', 'cv2.dnn_superres',
    'cv2.dpm', 'cv2.fisheye', 'cv2.flann', 'cv2.freetype', 'cv2.ft',
    'cv2.hfs', 'cv2.img_hash', 'cv2.ipp', 'cv2.kinfu', 'cv2.large_kinfu',
    'cv2.line_descriptor', 'cv2.linemod', 'cv2.mcc', 'cv2.motempl',
    'cv2.multicalib', 'cv2.oak', 'cv2.objdetect', 'cv2.omnidir',
    'cv2.optflow', 'cv2.phase_unwrapping', 'cv2.plot', 'cv2.pp_match',
    'cv2.quality', 'cv2.rapid', 'cv2.reg', 'cv2.rgbd', 'cv2.sfm',
    'cv2.shape', 'cv2.signal', 'cv2.stereo', 'cv2.structured_light',
    'cv2.superres', 'cv2.surface_matching', 'cv2.wechat_qrcode',
    'cv2.ximgproc', 'cv2.xphoto',
    # OpenCV 视频/显示后端 —— 被控端不显示画面也不开摄像头
    'cv2.videoio', 'cv2.highgui', 'cv2.video', 'cv2.videostab',
    # ============ pyautogui 附属 ============
    'mouseinfo', 'pygetwindow', 'pyscreeze', 'pytweening', 'pymsgbox',
    # ============ numpy 测试/分发工具 ============
    'numpy.testing', 'numpy.f2py',
]

import os as _os
# v3.55: 随程序内置官方签名 Wintun 0.14.1 (amd64) DLL，驱动内嵌其中
WINTUN_DATAS = [(_os.path.join(SPECPATH, 'wintun', 'wintun.dll'), 'wintun'),
                (_os.path.join(SPECPATH, 'wintun', 'LICENSE.txt'), 'wintun')]

a = Analysis(
    ['remote.py'],
    pathex=[],
    binaries=[],
    datas=WINTUN_DATAS,
    hiddenimports=['Crypto.Cipher._raw_aes', 'Crypto.Util._raw_api',
                   'av', 'av.codec', 'av.video', 'av.video.frame',
                   'av.audio', 'av.packet', 'array', 'win32com.client', 'win32com', 'pythoncom', 'pywintypes',
                   'win32pipe', 'win32file', 'win32security',
                   'urllib.request', 'http.client', 'xml.etree.ElementTree',
                   'dxcam', 'comtypes', 'comtypes.client',
                   'comtypes._post_coinit.unknwn', 'ctypes.wintypes',
                   # v3.53: 自研 WireGuard Mesh（延迟 import，须显式纳入）
                   'wgmesh', 'cryptography', 'cryptography.hazmat.bindings._rust',
                   'cryptography.hazmat.primitives.asymmetric.x25519',
                   'cryptography.hazmat.primitives.ciphers.aead',
                   'cryptography.hazmat.primitives.hashes',
                   'nacl', 'nacl.bindings', 'nacl.bindings.crypto_aead', 'cffi'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='remote_host',
    icon='app.ico',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
