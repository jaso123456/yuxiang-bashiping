import uvicorn
from fastapi import FastAPI, HTTPException, Body
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
import yt_dlp
import logging
import sys

# 1. 配置日志系统，方便看到报错
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)

# 2. 初始化 API 服务
app = FastAPI(title="AICG Media Scraper")

# 3. 允许跨域 (CORS)，这样前端网页才能连接到这个后端
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 定义请求的数据格式
class ScrapeRequest(BaseModel):
    url: str

# 辅助函数：验证 URL 格式
def is_valid_url(url):
    try:
        parsed = urlparse(url)
        return bool(parsed.netloc) and bool(parsed.scheme)
    except:
        return False

# 辅助函数：根据文件后缀判断类型
def get_media_type(src):
    src = src.lower()
    # 视频格式
    if src.endswith(('.mp4', '.webm', '.mkv', '.mov', '.m4v', '.avi', '.flv')):
        return 'video'
    # GIF 格式
    elif src.endswith('.gif'):
        return 'gif'
    # 图片格式
    elif src.endswith(('.jpg', '.jpeg', '.png', '.webp', '.svg', '.bmp', '.tiff')):
        return 'image'
    return 'unknown'

# 核心接口：接收 URL，返回素材列表
@app.post("/api/extract")
async def extract_media(request: ScrapeRequest = Body(...)):
    target_url = request.url
    logger.info(f"正在处理链接: {target_url}")
    
    if not is_valid_url(target_url):
        raise HTTPException(status_code=400, detail="无效的 URL，请包含 http:// 或 https://")

    extracted_assets = []
    
    # 伪装成 Chrome 浏览器
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }

    # --- 第一步：尝试使用 yt-dlp 解析视频 (支持 B站, YouTube, 抖音等) ---
    logger.info("尝试使用 yt-dlp 解析视频流...")
    ydl_opts = {
        'quiet': True,              # 安静模式，不输出太多废话
        'no_warnings': True,        # 不显示警告
        'extract_flat': True,       # 快速提取模式
        'skip_download': True,      # 只分析不下载
        'ignoreerrors': True,       # 忽略错误继续执行
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(target_url, download=False)
            if info:
                # yt-dlp 可能返回单个视频信息，也可能返回列表（entries）
                entries = info.get('entries', [info])
                for entry in entries:
                    if not entry: continue
                    
                    video_url = entry.get('url')
                    # 如果直接 url 为空，尝试从 formats 里找最佳 mp4
                    if not video_url and entry.get('formats'):
                        formats = entry.get('formats')
                        # 优先找 mp4
                        mp4s = [f for f in formats if f.get('ext') == 'mp4']
                        if mp4s:
                            # 取最后一个通常是质量最好的
                            video_url = mp4s[-1].get('url')
                        else:
                            # 没 mp4 就随便取一个
                            video_url = formats[-1].get('url')

                    if video_url:
                        extracted_assets.append({
                            "type": "video",
                            "src": video_url,
                            "thumbnail": entry.get('thumbnail'),
                            "title": entry.get('title') or "Video"
                        })
    except Exception as e:
        logger.warning(f"yt-dlp 解析未找到视频或出错: {str(e)}")

    # --- 第二步：使用 BeautifulSoup 解析网页上的图片和普通 HTML5 视频 ---
    logger.info("尝试解析网页静态图片和素材...")
    try:
        response = requests.get(target_url, headers=headers, timeout=15)
        soup = BeautifulSoup(response.content, 'html.parser')

        # 1. 抓取所有 <img> 标签
        for img in soup.find_all('img'):
            # 很多网站懒加载，图片链接可能在 data-src 里
            src = img.get('src') or img.get('data-src') or img.get('data-original')
            if src:
                # 处理相对路径 (例如 /images/logo.png -> https://site.com/images/logo.png)
                if src.startswith('//'): src = 'https:' + src
                if not src.startswith('http'): src = urljoin(target_url, src)
                
                m_type = get_media_type(src)
                if m_type in ['image', 'gif']:
                    extracted_assets.append({
                        "type": m_type,
                        "src": src,
                        "thumbnail": src,
                        "title": img.get('alt') or "Image"
                    })
                    
        # 2. 抓取所有 <video> 标签 (HTML5 原生视频)
        for video in soup.find_all('video'):
            src = video.get('src')
            poster = video.get('poster')
            if src:
                if not src.startswith('http'): src = urljoin(target_url, src)
                extracted_assets.append({
                    "type": "video", 
                    "src": src, 
                    "thumbnail": urljoin(target_url, poster) if poster else None,
                    "title": "HTML5 Video"
                })
            else:
                # 检查 <source> 子标签
                for source in video.find_all('source'):
                    src = source.get('src')
                    if src:
                        if not src.startswith('http'): src = urljoin(target_url, src)
                        extracted_assets.append({
                            "type": "video", 
                            "src": src, 
                            "thumbnail": urljoin(target_url, poster) if poster else None,
                            "title": "HTML5 Video"
                        })

    except Exception as e:
        logger.error(f"静态网页解析出错: {str(e)}")

    # --- 第三步：去重 (去掉重复的链接) ---
    unique_assets = []
    seen_urls = set()
    for asset in extracted_assets:
        if asset.get('src') and asset['src'] not in seen_urls:
            seen_urls.add(asset['src'])
            unique_assets.append(asset)
            
    logger.info(f"解析完成，共找到 {len(unique_assets)} 个素材")
    return {"status": "success", "data": unique_assets}

# 启动入口
if __name__ == "__main__":
    print("正在启动 AICG 媒体嗅探器后端...")
    uvicorn.run(app, host="0.0.0.0", port=8000)