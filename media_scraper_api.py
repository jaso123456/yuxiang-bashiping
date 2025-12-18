import uvicorn
from fastapi import FastAPI, HTTPException, Body, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
import yt_dlp
import logging
import sys
import re  # 用于正则提取
import json # 用于解析 Pinterest 数据

# 1. 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)

# 2. 初始化 API
app = FastAPI(title="YUXIANG Media Scraper")

# 3. 允许跨域
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

class ScrapeRequest(BaseModel):
    url: str

def get_media_type(src):
    src = src.lower()
    if src.endswith(('.mp4', '.webm', '.mkv', '.mov', '.m4v', '.flv')):
        return 'video'
    elif src.endswith('.gif'):
        return 'gif'
    elif src.endswith(('.jpg', '.jpeg', '.png', '.webp', '.svg', '.bmp')):
        return 'image'
    return 'unknown'

# --- 核心功能 1: 嗅探地址 ---
@app.post("/api/extract")
async def extract_media(request: ScrapeRequest = Body(...)):
    target_url = request.url
    logger.info(f"正在分析链接: {target_url}")
    
    extracted_assets = []
    
    # 伪装头 (Pinterest 对 UA 很敏感)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": target_url,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5"
    }

    # 1. 优先尝试 Meta 标签解析 (针对 Pinterest/Instagram 等社交网站)
    # 这些网站通常把高清图/视频放在 <meta property="og:..."> 标签里
    try:
        logger.info("正在尝试 Meta 标签解析...")
        response = requests.get(target_url, headers=headers, timeout=10)
        soup = BeautifulSoup(response.content, 'html.parser')

        # 抓取 OG 视频
        og_video = soup.find("meta", property="og:video") or soup.find("meta", property="og:video:url") or soup.find("meta", property="og:video:secure_url")
        # 抓取 OG 图片
        og_image = soup.find("meta", property="og:image") or soup.find("meta", property="og:image:url") or soup.find("meta", property="og:image:secure_url")
        
        if og_video and og_video.get("content"):
            src = og_video.get("content")
            extracted_assets.append({
                "type": "video",
                "src": src,
                "thumbnail": og_image.get("content") if og_image else None,
                "title": "Social Video",
                "referer": target_url
            })
            logger.info("通过 Meta 标签找到视频")
        elif og_image and og_image.get("content"):
             src = og_image.get("content")
             extracted_assets.append({
                "type": "image",
                "src": src,
                "thumbnail": src,
                "title": "Social Image",
                "referer": target_url
            })
             logger.info("通过 Meta 标签找到图片")

    except Exception as e:
        logger.warning(f"Meta 解析失败: {str(e)}")

    # 2. yt-dlp 解析 (核心视频解析)
    # 如果 Meta 没找到视频，或者用户想要更高清的，再试 yt-dlp
    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'extract_flat': False, 
        'skip_download': True,
        'ignoreerrors': True,
        # 排除 m3u8，只要直链
        'format': 'best[ext=mp4][protocol^=http]/best[ext=flv][protocol^=http]/best[protocol^=http]/best',
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(target_url, download=False)
            if info:
                entries = info.get('entries', [info])
                for entry in entries:
                    if not entry: continue
                    
                    video_url = None
                    if entry.get('url') and '.m3u8' not in entry.get('url'):
                        video_url = entry.get('url')
                    else:
                        formats = entry.get('formats', [])
                        for f in reversed(formats):
                            f_url = f.get('url', '')
                            if f_url.startswith('http') and '.m3u8' not in f_url:
                                video_url = f_url
                                if f.get('ext') == 'mp4': break
                    
                    if video_url:
                        # 避免重复 (如果 Meta 已经找到了同样的链接)
                        if not any(a['src'] == video_url for a in extracted_assets):
                            logger.info(f"yt-dlp 找到视频: {video_url[:30]}...")
                            extracted_assets.append({
                                "type": "video",
                                "src": video_url, 
                                "thumbnail": entry.get('thumbnail'),
                                "title": entry.get('title') or "Video",
                                "referer": target_url 
                            })

    except Exception as e:
        logger.warning(f"yt-dlp 解析跳过: {str(e)}")

    # 3. Pinterest 专用深度解析 (JSON 数据挖掘)
    if 'pinterest' in target_url and not any(a['type'] == 'video' for a in extracted_assets):
        try:
            logger.info("尝试 Pinterest 深度解析 (PWS_DATA)...")
            if 'response' not in locals():
                 response = requests.get(target_url, headers=headers, timeout=10)
            
            # 方法 A: 尝试解析 __PWS_DATA__ JSON
            # Pinterest 将视频数据藏在这个 script 标签里
            script_tag = soup.find('script', id='__PWS_DATA__')
            if script_tag:
                try:
                    data = json.loads(script_tag.string)
                    # 递归查找 JSON 中的 mp4 链接
                    def find_mp4(obj):
                        if isinstance(obj, str):
                            if '.mp4' in obj and obj.startswith('http'):
                                return [obj]
                        elif isinstance(obj, list):
                            res = []
                            for item in obj:
                                res.extend(find_mp4(item))
                            return res
                        elif isinstance(obj, dict):
                            res = []
                            for v in obj.values():
                                res.extend(find_mp4(v))
                            return res
                        return []
                    
                    found_urls = find_mp4(data)
                    # 过滤并去重，优先找高清 720p
                    video_urls = list(set([u for u in found_urls if 'pinimg' in u]))
                    video_urls.sort(key=lambda x: '720p' in x, reverse=True)

                    if video_urls:
                        extracted_assets.append({
                            "type": "video",
                            "src": video_urls[0],
                            "thumbnail": None,
                            "title": "Pinterest Video (PWS)",
                            "referer": target_url
                        })
                        logger.info(f"Pinterest PWS 解析成功: {video_urls[0]}")
                except Exception as json_err:
                    logger.warning(f"PWS JSON 解析失败: {json_err}")

            # 方法 B: 如果 JSON 失败，尝试更宽泛的正则 (原有逻辑增强)
            if not any(a['type'] == 'video' for a in extracted_assets):
                logger.info("尝试正则暴力提取...")
                # 寻找所有 .mp4 结尾的 URL
                video_matches = re.findall(r'(https?://[^"\'\s]+\.mp4)', response.text)
                
                # 清洗 URL (去掉转义斜杠)
                clean_urls = [u.replace('\\/', '/') for u in video_matches]
                # 过滤掉不相关的 mp4
                clean_urls = list(set([u for u in clean_urls if 'pinterest' in u or 'pinimg' in u]))
                
                best_video = None
                for v in clean_urls:
                    if '720p' in v:
                        best_video = v
                        break
                if not best_video and clean_urls:
                    best_video = clean_urls[0]
                
                if best_video:
                    extracted_assets.append({
                        "type": "video",
                        "src": best_video,
                        "thumbnail": None,
                        "title": "Pinterest Video (Regex)",
                        "referer": target_url
                    })
                    logger.info(f"Pinterest 正则补救成功: {best_video}")

        except Exception as e:
            logger.warning(f"Pinterest 解析补充失败: {str(e)}")

    # 4. 普通图片解析 (兜底)
    if not extracted_assets:
        try:
            # 确保 soup 存在
            if 'soup' not in locals():
                if 'response' not in locals(): response = requests.get(target_url, headers=headers, timeout=10)
                soup = BeautifulSoup(response.content, 'html.parser')

            for img in soup.find_all('img'):
                src = img.get('src') or img.get('data-src')
                # 过滤掉太小的图标和头像
                if src and ('icon' not in src) and ('avatar' not in src):
                    if src.startswith('//'): src = 'https:' + src
                    if not src.startswith('http'): src = urljoin(target_url, src)
                    
                    # 简单的过滤：Pinterest 的大图通常包含 'originals' 或 '564x'
                    if 'pinimg.com' in src:
                        # 尝试把小图替换成大图
                        src = src.replace('236x', 'originals').replace('564x', 'originals')

                    m_type = get_media_type(src)
                    if m_type in ['image', 'gif']:
                        extracted_assets.append({
                            "type": m_type,
                            "src": src,
                            "thumbnail": src,
                            "title": "Web Image",
                            "referer": target_url
                        })
        except Exception as e:
            logger.error(f"静态图片解析错误: {str(e)}")

    # 去重
    unique_assets = []
    seen = set()
    for asset in extracted_assets:
        if asset.get('src') and asset['src'] not in seen:
            seen.add(asset['src'])
            unique_assets.append(asset)
            
    return {"status": "success", "data": unique_assets}

# --- 核心功能 2: 中转代理 ---
@app.get("/api/proxy")
async def proxy_stream(url: str = Query(..., description="URL"), referer: str = Query(None)):
    if not url: raise HTTPException(status_code=400)
    
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
    if referer: headers["Referer"] = referer

    try:
        r = requests.get(url, headers=headers, stream=True, timeout=15)
        return StreamingResponse(r.iter_content(chunk_size=8192), status_code=r.status_code, media_type=r.headers.get("content-type"))
    except Exception as e:
        logger.error(f"代理失败: {str(e)}")
        raise HTTPException(status_code=500)

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
