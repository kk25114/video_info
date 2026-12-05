#!/usr/bin/env python3
"""
视频文稿获取脚本 - 完整解决方案

功能：
- 从频道、播放列表或单个视频获取文稿
- 支持官方字幕和AI语音识别双重方案
- 智能错误处理和重试机制
- 自动摘要生成和错别字校正
- Git自动提交集成

使用方法：
    # 基本使用 - 获取频道所有新视频
    python3 get_transcripts.py "https://www.youtube.com/@question-dialectic/videos" --output_dir "1.大问题"
    
    # 完整功能 - 包含摘要和校正
    python3 get_transcripts.py "https://www.youtube.com/@sunriches/videos" \
        --output_dir "2.sunrich" --auto-commit --summarize --correct
    
    # 使用Whisper模型
    python3 get_transcripts.py "https://www.youtube.com/@yuegemovie" \
        --output_dir "3.越哥说电影" --asr whisper --whisper_model medium

依赖环境：
    pip install youtube-transcript-api yt-dlp requests opencc funasr whisper
    apt install ffmpeg  # Ubuntu/Debian

配置文件：
    创建config.json文件，添加DeepSeek API密钥：
    {"DEEPSEEK_API_KEY": "sk-xxxxxxxxxxxxxxxxxxxx"}
"""

import os
import argparse
import re
import json
import requests
import subprocess
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api.proxies import GenericProxyConfig

USE_TUN_MODE = os.environ.get("VIDEO_INFO_USE_TUN", "").strip().lower() not in ("", "0", "false", "no")
PROXY = "http://172.23.240.1:10806"
YOUTUBE_PROXY = os.environ.get("YOUTUBE_PROXY", PROXY).strip()
PROXY_ENV_KEYS = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")

# ---- 代理兜底设置 ----
# TUN 模式下由系统接管路由，不再显式注入代理。
if USE_TUN_MODE:
    for key in PROXY_ENV_KEYS:
        os.environ.pop(key, None)
else:
    # 支持网络代理配置，确保在中国大陆环境也能正常访问YouTube
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        os.environ.setdefault(key, PROXY)
os.environ.setdefault("NO_PROXY", "localhost,127.0.0.1,::1")

# 全局变量，用于懒加载 ASR 模型，避免重复加载
asr_model = None
YOUTUBE_COOKIES_PATH = '/home/github/video_info/cookies.txt'
YTDLP_AUDIO_FORMAT = (
    'bestaudio[ext=m4a][protocol=https]/'
    'bestaudio[protocol=https]/'
    'bestaudio/'
    '18/'
    'best[ext=mp4][protocol=https]/'
    'best'
)
YTDLP_MWEB_FALLBACK_FORMAT = '18'
# 当前网络代理对 googlevideo.com 的整段请求容易返回 403，分块 Range 请求更稳定。
# 可通过环境变量覆盖；设为空字符串可关闭分块下载。
YTDLP_HTTP_CHUNK_SIZE = os.environ.get('YTDLP_HTTP_CHUNK_SIZE', '5M').strip()
YTDLP_DOWNLOAD_RETRIES = os.environ.get('YTDLP_DOWNLOAD_RETRIES', '10').strip() or '10'
YTDLP_FRAGMENT_RETRIES = os.environ.get('YTDLP_FRAGMENT_RETRIES', '10').strip() or '10'
DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEEPSEEK_CHAT_COMPLETIONS_URL = f"{DEEPSEEK_BASE_URL}/chat/completions"
DEEPSEEK_MODEL = "deepseek-flash"

# FunASR 模型缓存目录。使用用户目录，避免把运行账号写死为某个用户名。
FUNASR_MODEL_CACHE_ROOT = Path(
    os.environ.get(
        "FUNASR_MODEL_CACHE_ROOT",
        str(Path.home() / ".cache" / "modelscope" / "hub" / "models" / "iic"),
    )
).expanduser()
FUNASR_MODEL_CACHE_NAMES = {
    "model": "speech_seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404-pytorch",
    "vad_model": "speech_fsmn_vad_zh-cn-16k-common-pytorch",
    "punc_model": "punc_ct-transformer_zh-cn-common-vocab272727-pytorch",
}


def get_yt_dlp_bin() -> str:
    """优先使用 ~/.local/bin/yt-dlp（官方独立最新版，自带 Python 3.13+ 与最新 EJS），否则回退 PATH 中的 yt-dlp。"""
    local_bin = os.path.expanduser('~/.local/bin/yt-dlp')
    if os.path.isfile(local_bin) and os.access(local_bin, os.X_OK):
        return local_bin
    return shutil.which('yt-dlp') or 'yt-dlp'


def get_yt_dlp_runtime_args():
    """优先启用 Node.js 运行时，避免 yt-dlp 在 YouTube 提取阶段缺少 JS 运行时。"""
    node_path = shutil.which('node')
    if node_path:
        return ['--js-runtimes', f'node:{node_path}', '--remote-components', 'ejs:github']
    deno_path = shutil.which('deno')
    if deno_path:
        return ['--js-runtimes', f'deno:{deno_path}', '--remote-components', 'ejs:github']
    return []


def get_youtube_cookies_args():
    """如果 cookies 文件存在则返回对应参数。"""
    if os.path.isfile(YOUTUBE_COOKIES_PATH):
        return ['--cookies', YOUTUBE_COOKIES_PATH]
    return []


def get_youtube_proxy_args():
    """YouTube 在 WSL/TUN 下可能直连不可达，yt-dlp 单独走本机代理。"""
    if YOUTUBE_PROXY:
        return ['--proxy', YOUTUBE_PROXY]
    return []


def get_youtube_download_args():
    """返回媒体下载的分块与重试参数，降低代理对大请求的 403/中断概率。"""
    args = [
        '--retries', YTDLP_DOWNLOAD_RETRIES,
        '--fragment-retries', YTDLP_FRAGMENT_RETRIES,
        '--file-access-retries', '3',
    ]
    if YTDLP_HTTP_CHUNK_SIZE:
        args.extend(['--http-chunk-size', YTDLP_HTTP_CHUNK_SIZE])
    return args


def get_youtube_proxy_config():
    """youtube-transcript-api 官方字幕请求专用代理。"""
    if not YOUTUBE_PROXY:
        return None
    return GenericProxyConfig(
        http_url=YOUTUBE_PROXY,
        https_url=YOUTUBE_PROXY,
    )


def get_funasr_model_kwargs(cache_root=None):
    """优先使用已下载的 FunASR 模型，避免启动时访问 ModelScope 元数据接口。

    FunASR 的 ``disable_update=True`` 只关闭版本检查，使用模型别名时仍可能
    调用 ModelScope 下载接口。传入包含配置和权重的本地目录，并关闭
    ``check_latest``，才能在网络不稳定时可靠地离线启动。
    """
    root = Path(cache_root).expanduser() if cache_root else FUNASR_MODEL_CACHE_ROOT
    local_paths = {
        key: root / directory_name
        for key, directory_name in FUNASR_MODEL_CACHE_NAMES.items()
    }
    cache_complete = all(
        path.is_dir()
        and (path / "config.yaml").is_file()
        and (path / "model.pt").is_file()
        for path in local_paths.values()
    )
    if cache_complete:
        return {
            **{key: str(path) for key, path in local_paths.items()},
            "check_latest": False,
        }

    # 新机器尚未下载模型时，保留 FunASR 的标准别名和远程下载行为。
    return {
        "model": "paraformer-zh",
        "vad_model": "fsmn-vad",
        "punc_model": "ct-punc-c",
    }


def fetch_youtube_transcript_text(video_id):
    """使用新版 youtube-transcript-api 获取并拼接官方字幕。"""
    transcript_api = YouTubeTranscriptApi(proxy_config=get_youtube_proxy_config())
    transcript = transcript_api.fetch(
        video_id,
        languages=['zh-Hans', 'zh-CN', 'zh', 'en'],
    )
    return '\n\n'.join(item.text for item in transcript)

def build_deepseek_session():
    """创建用于访问 DeepSeek 的会话。DeepSeek 固定直连。"""
    s = requests.Session()
    s.trust_env = False
    s.proxies = {}
    return s

def get_youtube_po_token():
    """从环境变量或 config.json 读取 YouTube GVS PO Token。优先环境变量。"""
    token = os.environ.get('YT_PO_TOKEN')
    if token:
        return token
    cfg = 'config.json'
    if os.path.exists(cfg):
        try:
            with open(cfg, 'r', encoding='utf-8') as f:
                data = json.load(f)
                t = data.get('YT_PO_TOKEN')
                if t:
                    return t
        except Exception:
            pass
    return None

def build_youtube_extractor_args(client: str = 'tv') -> str:
    """构造 yt-dlp 的 --extractor-args 字符串，自动拼接 po_token（如存在）。"""
    extractor_args = [f"player_client={client}"]
    token = get_youtube_po_token()
    if token:
        extractor_args.append(f"po_token={client}.gvs+{token}")
    return f"youtube:{';'.join(extractor_args)}"


def build_youtube_audio_download_cmd(
    video_url: str,
    audio_path: str,
    runtime_args: list[str],
    cookies_args: list[str],
    *,
    with_cookies: bool = False,
    player_client: str | None = None,
    format_selector: str = YTDLP_AUDIO_FORMAT,
) -> list[str]:
    """构造音频下载命令，允许为兜底策略指定独立客户端和格式。"""
    # Keep unrelated plugins from invoking unavailable local services.
    cmd = [get_yt_dlp_bin(), '--no-plugin-dirs']
    if with_cookies and cookies_args:
        cmd.extend(cookies_args)
    cmd.extend([
        *get_youtube_proxy_args(),
        *runtime_args,
        *get_youtube_download_args(),
    ])
    if player_client:
        cmd.extend(['--extractor-args', build_youtube_extractor_args(player_client)])
    cmd.extend([
        '-f', format_selector,
        '--no-playlist',
        '-x', '--audio-format', 'mp3', '--audio-quality', '128K',
        '--output', audio_path,
        video_url,
    ])
    return cmd


def build_youtube_audio_download_strategies(
    video_url: str,
    audio_path: str,
    runtime_args: list[str],
    cookies_args: list[str] | None = None,
) -> list[tuple[str, list[str]]]:
    """优先使用默认 HTTPS 音频格式；遇到风控时回退到带 cookies 的默认格式与 mweb/18 兼容流。"""
    strategies = [
        (
            "默认HTTPS音频格式",
            build_youtube_audio_download_cmd(
                video_url,
                audio_path,
                runtime_args,
                [],
            ),
        ),
    ]
    if cookies_args:
        strategies.append(
            (
                "默认HTTPS音频格式(带cookies)",
                build_youtube_audio_download_cmd(
                    video_url,
                    audio_path,
                    runtime_args,
                    cookies_args,
                    with_cookies=True,
                ),
            )
        )
    strategies.append(
        (
            "兼容流(mweb/18,不带cookies)",
            build_youtube_audio_download_cmd(
                video_url,
                audio_path,
                runtime_args,
                [],
                player_client='mweb',
                format_selector=YTDLP_MWEB_FALLBACK_FORMAT,
            ),
        )
    )
    return strategies


def check_dependencies():
    """检查脚本所需的外部命令行工具是否存在。"""
    if not shutil.which(get_yt_dlp_bin()):
        print("错误: 核心依赖 'yt-dlp' 未找到。")
        print("请确保 yt-dlp 已安装并位于您系统的 PATH 环境变量中。")
        print("安装指南: https://github.com/yt-dlp/yt-dlp")
        exit(1)
    if not shutil.which('ffmpeg'):
        print("错误: 依赖 'ffmpeg' 未找到。")
        print("ffmpeg 是从视频中提取音频所必需的。")
        print("请根据您的操作系统进行安装。例如在 Ubuntu/Debian 上: sudo apt update && sudo apt install ffmpeg")
        exit(1)

def _normalize_single_video_url(u: str) -> str | None:
    """若传入的是单个视频（watch 链接 / youtu.be / 11位ID），归一化为 watch 链接。否则返回 None。"""
    u = u.strip()
    # youtu.be 短链
    m = re.search(r"https?://(?:www\.)?youtu\.be/([A-Za-z0-9_-]{11})", u)
    if m:
        return f"https://www.youtube.com/watch?v={m.group(1)}"
    # watch 链接
    if re.search(r"https?://(?:www\.)?youtube\.com/watch\?", u):
        return u
    # 仅给了 11 位视频ID
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", u):
        return f"https://www.youtube.com/watch?v={u}"
    return None


def get_video_links_from_url(youtube_url, output_dir=None, candidate_size: int = 20):
    """使用 yt-dlp 从给定的 YouTube 频道/播放列表/视频链接获取视频 URL 列表。

    约定：
    - 如果输出目录中已存在 `processed_videos.log`（表示非首次运行），
      则进入“快速模式”，仅抓取最新 candidate_size 条候选视频；新增视频判定仅按“是否已处理过的ID”。
    - 如果不存在该文件（首次运行），抓取该来源的所有视频。

    说明：`--dateafter` 在 `--flat-playlist` 下无效，因此本函数只做“候选集合”抓取，
    真正的“按上传日期过滤”放在主流程中逐条读取元数据后完成。
    """
    use_fast_mode = False
    if output_dir:
        processed_log_path_hint = os.path.join(output_dir, 'processed_videos.log')
        if os.path.exists(processed_log_path_hint):
            use_fast_mode = True
            print(f"📄 检测到 processed_videos.log，使用快速模式（候选取最新{candidate_size}条，按ID判定新增）")
    
    if not use_fast_mode:
        print(f"正在从目标链接获取所有视频 URL: {youtube_url}（首次运行，耗时~47秒）")
    
    # 若输入本身就是“单个视频”，直接返回该视频链接，避免 --get-url 产生 googlevideo 直链
    single = _normalize_single_video_url(youtube_url)
    if single:
        return [single]

    try:
        # 构造 yt-dlp 命令（列表阶段不强制客户端，避免无谓的 403）
        command = [
            get_yt_dlp_bin(),
            *get_youtube_proxy_args(),
            *get_yt_dlp_runtime_args(),
            *get_youtube_cookies_args(),
            '--flat-playlist'
        ]
        
        # 快速模式：只获取最新 candidate_size 个视频（YouTube按时间倒序，最新在前）
        if use_fast_mode:
            command.extend(['--playlist-end', str(candidate_size)])
        
        command.extend(['--get-url', youtube_url])
        result = subprocess.run(
            command, capture_output=True, text=True, check=True, timeout=180
        )
        links = result.stdout.strip().splitlines()
        if not links:
            print("警告: 未能从提供的链接中找到任何视频。请检查链接是否有效。")
        else:
            if use_fast_mode:
                print(f"✅ 成功获取 {len(links)} 个视频（快速模式），随后将通过ID集合判定新增")
            else:
                print(f"✅ 成功获取 {len(links)} 个视频链接")
        return links
    except subprocess.TimeoutExpired:
        print("错误: yt-dlp 获取视频列表超时 (180秒)。")
        return []
    except subprocess.CalledProcessError as e:
        print(f"执行 yt-dlp 时出错。请确保链接有效，且 yt-dlp 是最新版本。\n错误详情: {e.stderr.strip()}")
        return []
    except Exception as e:
        print(f"获取视频链接时发生未知错误: {e}")
        return []

def sanitize_filename(title):
    """将字符串清理为有效的文件名。"""
    sanitized = re.sub(r'[\\/*?:"<>|]', "", title)
    sanitized = sanitized.replace(' ', '_')
    return sanitized[:100]



def get_video_id(url):
    """从 URL 中提取 YouTube 视频 ID。仅匹配标准位置，避免误命中如 mv=m、vprv=1。"""
    # 优先匹配 watch?v=ID
    m = re.search(r"[?&]v=([A-Za-z0-9_-]{11})", url)
    if m:
        return m.group(1)
    # youtu.be/ID
    m = re.search(r"https?://(?:www\.)?youtu\.be/([A-Za-z0-9_-]{11})", url)
    if m:
        return m.group(1)
    return None

def format_transcript_text(text, asr_provider='whisper'):
    """清理转录文本。"""
    if not text:
        return ""
    
    import re
    
    # 对 Whisper 的输出：移除所有标点和空格，按行合并
    if asr_provider == 'whisper':
        lines = text.split('\n')
        cleaned_lines = []
        for line in lines:
            line_no_punct = re.sub(r'[^\u4e00-\u9fff\w\s]', '', line)
            line_no_space = re.sub(r'\s+', '', line_no_punct)
            if line_no_space:
                cleaned_lines.append(line_no_space)
        return '\n'.join(cleaned_lines)
        
    # 对 FunASR 的输出：仅清理首尾空白，保留其原生标点和格式
    elif asr_provider == 'funasr':
        return text.strip()
        
    return text

def transcribe_audio_fallback(video_url, output_dir, base_filename, args):
    """使用指定的ASR引擎从音频转录文稿作为备用方案。"""
    global asr_model
    print(f"--> 备用方案: 正在尝试使用 {args.asr} 从音频转录...")

    audio_filename = f"{base_filename}.mp3"
    audio_path = os.path.join(output_dir, audio_filename)
    
    try:
        # 1. 下载音频
        print(f"    1/3: 正在下载音频: {video_url}")
        runtime_args = get_yt_dlp_runtime_args()
        cookies_args = get_youtube_cookies_args()
        strategies = build_youtube_audio_download_strategies(
            video_url,
            audio_path,
            runtime_args,
            cookies_args,
        )

        last_err = None
        for desc, cmd in strategies:
            try:
                print(f"    -> 尝试下载策略: {desc}")
                subprocess.run(cmd, check=True, capture_output=True, text=True)
                print(f"    -> 下载成功: {desc}")
                break
            except subprocess.CalledProcessError as e_try:
                last_err = e_try
                print(f"    -> 下载失败: {desc}")
                error_text = (e_try.stderr or e_try.stdout or '').strip()
                if error_text:
                    # 只打印末尾，保留 HTTP 错误和 traceback，同时避免日志被完整 URL 淹没。
                    error_tail = '\n'.join(error_text.splitlines()[-6:])
                    print(f"       错误详情:\n{error_tail}")
        else:
            # 所有策略均失败
            raise last_err if last_err else subprocess.CalledProcessError(1, strategies[-1][1], stderr='all strategies failed')

        # 2. 根据选择加载模型并转录
        transcript_text = ""
        
        if args.asr == 'funasr':
            if asr_model is None:
                print(f"    2/3: 首次加载 FunASR 模型 (paraformer-zh)...")
                from funasr import AutoModel
                funasr_model_kwargs = get_funasr_model_kwargs()
                if funasr_model_kwargs.get("check_latest") is False:
                    print("        检测到本地模型缓存，使用离线模式加载（跳过 ModelScope 检查）。")
                else:
                    print("        未找到完整本地缓存，将从 ModelScope 下载模型。")
                asr_model = AutoModel(
                    **funasr_model_kwargs,
                    disable_update=True,
                )
            
            print("        正在进行语音识别，这可能需要一些时间...")
            result = asr_model.generate(input=audio_path)
            
            if result and result[0].get("sentence_info"):
                sentences = [s['text'] for s in result[0]['sentence_info']]
                transcript_text = '\n'.join(sentences)
                print(f"    -> FunASR 转录完成，并已按句子分段 (共 {len(sentences)} 句)。")
            elif result and result[0].get("text"): # Fallback if sentence_info is not available
                transcript_text = result[0]['text']
                print("    -> FunASR 转录完成 (单段文本)，已自动添加标点。")

        elif args.asr == 'whisper':
            if asr_model is None:
                print(f"    2/3: 首次加载 Whisper 模型 ({args.whisper_model})...")
                import whisper
                asr_model = whisper.load_model(args.whisper_model)

            print("        正在进行语音识别，这可能需要一些时间...")
            result = asr_model.transcribe(audio_path, language="zh", fp16=False)
            if 'segments' in result and result['segments']:
                transcript_lines = [segment['text'] for segment in result['segments']]
                transcript_text = '\n'.join(transcript_lines)
                print(f"    -> 已采用 Whisper 原生分段，共 {len(transcript_lines)} 个片段。")
            else:
                transcript_text = result['text']
        
        if not transcript_text:
            print("    -> 警告：ASR未能生成任何文本。")
            return None

        # 3. 强制转换为简体中文和格式化
        print("    3/3: 后处理转录文本...")
        try:
            from opencc import OpenCC
            cc = OpenCC('t2s')
            simplified_text = cc.convert(transcript_text)
            
            # 根据 ASR 提供商选择不同的格式化策略
            formatted_text = format_transcript_text(simplified_text, args.asr)
            print(f"    -> 已完成文本格式化 ({args.asr} 模式)。")
            # 返回处理成功的文本
            return formatted_text
        except Exception as e:
            print(f"    -> 警告: 文本后处理失败: {e}。将返回原始转录文本。")
            return transcript_text

    except subprocess.CalledProcessError as e:
        # 智能判断 yt-dlp 的错误类型
        error_detail = (e.stderr or e.stdout or str(e)).strip()
        error_output = error_detail.lower()
        permanent_error_keywords = [
            'video unavailable', 'private video', 'members-only',
            'this video is private', 'this video is unavailable',
            'has been removed', 'login required', 'copyright',
            'video has been deleted', 'user has closed their account'
        ]
        is_permanent = any(keyword in error_output for keyword in permanent_error_keywords)

        if is_permanent:
            print(f"--> [yt-dlp下载失败] 检测到永久性错误，将记录ID。错误: {error_detail}")
            return "permanent_failure" # 返回一个特殊信号
        else:
            # 下载策略失败：给出简要指引
            if '403' in error_output or 'forbidden' in error_output:
                print("--> [下载403/受限] 已尝试 mweb/18 兼容流（不带cookies）。")
                print("    建议：配置 YT_PO_TOKEN 或更换网络环境后重试。")
            print(f"--> [yt-dlp下载失败] 检测到临时性错误，将可重试。错误: {error_detail}")
            return None # 返回 None 代表临时失败

    except Exception as e:
        print(f"--> [{args.asr} 备用方案失败] 发生未知错误，将可重试: {e}")
        return None # 其他所有错误都视为临时性
    finally:
        # 4. 清理临时音频文件
        if os.path.exists(audio_path):
            os.remove(audio_path)

def get_next_file_index(output_dir):
    """
    扫描输出目录，根据 'XXXX_title.md' 命名方案查找现有的最大文件序号。
    返回下一个要使用的索引。
    """
    max_index = 0
    if not os.path.isdir(output_dir):
        return 1  # 如果目录不存在，从 1 开始

    for filename in os.listdir(output_dir):
        match = re.match(r'^(\d+)_.*\.md$', filename)
        if match:
            current_index = int(match.group(1))
            if current_index > max_index:
                max_index = current_index
    return max_index + 1

def get_video_title(video_url):
    """使用 yt-dlp 获取视频的原始标题。"""
    print("--> 正在获取视频原始标题...")
    runtime_args = get_yt_dlp_runtime_args()
    cookies_args = get_youtube_cookies_args()

    attempts = [("不带cookies", [])]
    if cookies_args:
        attempts.append(("带cookies", cookies_args))

    for desc, extra_args in attempts:
        try:
            command = [
                get_yt_dlp_bin(),
                *get_youtube_proxy_args(),
                *runtime_args,
                *extra_args,
                '--print', 'title',
                '--no-playlist',
                video_url
            ]
            result = subprocess.run(
                command, capture_output=True, text=True, check=True, timeout=30
            )
            title = result.stdout.strip()
            if title:
                return title
        except Exception as e:
            print(f"--> 获取原始标题失败({desc}): {e}")

    return None

# 已移除 get_video_upload_date（未使用，且元数据阶段不再强制客户端）

def get_deepseek_api_key():
    """从 config.json 或环境变量中安全地加载 DeepSeek API Key。"""
    config_path = 'config.json'
    if os.path.exists(config_path):
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                config = json.load(f)
                api_key = config.get("DEEPSEEK_API_KEY")
                if api_key:
                    return api_key
        except (json.JSONDecodeError, IOError):
            print(f"警告: 读取或解析 '{config_path}' 文件时出错。")
    
    # 如果文件中没有，可以尝试从环境变量读取
    api_key_env = os.environ.get("DEEPSEEK_API_KEY")
    if api_key_env:
        return api_key_env
        
    return None

def generate_ai_summary(transcript_text):
    """使用 DeepSeek API 根据文稿生成简介和话题。"""
    print("--> 正在使用 DeepSeek API 生成简介和话题...")
    
    api_key = get_deepseek_api_key()
    if not api_key:
        print(f"    -> 警告: 未找到 DeepSeek API Key。已跳过此步骤。")
        return None

    api_url = DEEPSEEK_CHAT_COMPLETIONS_URL
    
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    
    prompt = (
        "你是一个专业的中文内容分析师。请根据以下视频文稿，分析其核心内容，并以严格的 JSON 格式返回一个包含以下两个键的对​​象：\n"
        "1. `description`: 一段约100-150字的简介，对读者清晰地介绍视频的主要内容、关键论点和结论 (字符串)。避免使用“本视频介绍了”、“该视频探讨了...”等引导语\n"
        "2. `tags`: 一个包含5个最相关的关键词的数组 (字符串数组)。\n\n"
        "确保你的回复只有纯粹的 JSON 对象，不包含任何额外的解释或标记。\n\n"
        "--- 文稿开始 ---\n"
        f"{transcript_text}\n"
        "--- 文稿结束 ---"
    )

    data = {
        "model": DEEPSEEK_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "response_format": {"type": "json_object"}
    }

    try:
        print("    1/2: 正在向 DeepSeek API 发送请求...")
        session = build_deepseek_session()
        response = session.post(api_url, headers=headers, json=data, timeout=180)
        response.raise_for_status()
        print("    2/2: 已收到 API 响应。")
        
        result = response.json()
        content_str = result['choices'][0]['message']['content']
        summary_data = json.loads(content_str)
        
        if 'description' in summary_data and 'tags' in summary_data:
            return summary_data
        else:
            print("    -> 错误: API 返回的 JSON 格式不符合预期。")
            return None

    except requests.exceptions.RequestException as e:
        print(f"    -> 错误: 调用 DeepSeek API 时出错: {e}")
        if hasattr(e, 'response') and e.response:
            print(f"    -> 响应内容: {e.response.text}")
        return None
    except (KeyError, IndexError, json.JSONDecodeError) as e:
        print(f"    -> 错误: 解析 API 响应失败: {e}")
        if 'response' in locals():
            print(f"    -> 完整响应: {response.text}")
        return None

def _split_text_for_correction(transcript_text: str, target_chars: int = 1600) -> list[str]:
    """按段落/句子将长文稿拆分为若干块，供并发调用 DeepSeek 校对。"""
    text = (transcript_text or "").strip()
    if not text or len(text) <= int(target_chars * 1.35):
        return [text] if text else []

    units = []
    for para in re.split(r"\n{2,}", text):
        para = para.strip()
        if not para:
            continue
        if len(para) <= target_chars:
            units.append(para)
        else:
            for sent in re.split(r"(?<=[。！？；\n])", para):
                if sent:
                    units.append(sent)

    chunks = []
    buf = ""
    for unit in units:
        sep = "\n\n" if (buf and "\n" not in unit and not buf.endswith(("，", "、"))) else ""
        if buf and len(buf) + len(sep) + len(unit) > target_chars:
            chunks.append(buf)
            buf = unit
        else:
            buf = f"{buf}{sep}{unit}" if buf else unit
    if buf:
        chunks.append(buf)
    return chunks or [text]


def _correct_chunk_with_deepseek(chunk_text: str, api_key: str, chunk_idx: int, total_chunks: int) -> str:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    prompt = (
        "你是一位专业的中文校对专家。请仔细检查并纠正下方文稿中的所有错别字、常见用词错误和明显的标点错误。日期,数字类型用数字标识出来。"
        "增加合理的段落，不要添加或删除内容，只做必要的文字校正。"
        "直接返回修订后的完整文稿，不要输出任何解释说明。\n\n"
        "--- 原文开始 ---\n"
        f"{chunk_text}\n"
        "--- 原文结束 ---"
    )
    data = {
        "model": DEEPSEEK_MODEL,
        "messages": [{"role": "user", "content": prompt}],
    }
    try:
        session = build_deepseek_session()
        resp = session.post(DEEPSEEK_CHAT_COMPLETIONS_URL, headers=headers, json=data, timeout=180)
        resp.raise_for_status()
        corrected = resp.json()['choices'][0]['message']['content'].strip()
        return corrected if corrected else chunk_text
    except Exception as e:
        print(f"    -> 第 {chunk_idx}/{total_chunks} 段校正失败: {e}，将保留原文。")
        return chunk_text


def correct_transcript_with_deepseek(transcript_text, max_workers: int = 4):
    """调用 DeepSeek API，对文稿进行错别字校正（长文自动分段并发），并保持原有段落结构。"""
    api_key = get_deepseek_api_key()
    if not api_key:
        print("--> 正在使用 DeepSeek API 进行错别字校正...")
        print("    -> 未找到 DEEPSEEK_API_KEY，跳过校正。")
        return transcript_text

    chunks = _split_text_for_correction(transcript_text)
    if not chunks:
        return transcript_text

    if len(chunks) == 1:
        print("--> 正在使用 DeepSeek API 进行错别字校正...")
        return _correct_chunk_with_deepseek(chunks[0], api_key, 1, 1)

    workers = max(1, min(max_workers, len(chunks)))
    print(f"--> 正在使用 DeepSeek API 进行错别字校正（{len(chunks)} 段 / {workers} 路并发）...")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(_correct_chunk_with_deepseek, chunk, api_key, idx + 1, len(chunks))
            for idx, chunk in enumerate(chunks)
        ]
        corrected_chunks = [fut.result() for fut in futures]
    return "\n\n".join(c for c in corrected_chunks if c)

def main(args):
    """主执行函数。"""
    check_dependencies()
    
    # 传递 output_dir 和候选窗口大小
    video_links = get_video_links_from_url(
        args.youtube_url,
        output_dir=args.output_dir,
        candidate_size=args.candidate_size
    )
    if not video_links:
        print("未获取到任何视频链接，程序退出。")
        return

    # 确保输出目录存在
    os.makedirs(args.output_dir, exist_ok=True)
    
    # 加载已处理和已失败的视频ID
    processed_log_path = os.path.join(args.output_dir, 'processed_videos.log')
    processed_ids = set()
    if os.path.exists(processed_log_path):
        with open(processed_log_path, 'r', encoding='utf-8') as f:
            processed_ids = set(line.strip() for line in f if line.strip())

    failed_log_path = os.path.join(args.output_dir, 'failed_videos.log')
    failed_ids = set()
    if os.path.exists(failed_log_path):
        with open(failed_log_path, 'r', encoding='utf-8') as f:
            failed_ids = set(line.strip() for line in f if line.strip())

    # 合并成一个总的跳过列表
    skip_ids = processed_ids.union(failed_ids)
    print(f"已加载 {len(processed_ids)} 条成功记录和 {len(failed_ids)} 条失败记录。共跳过 {len(skip_ids)} 个视频。")

    # 仅按“ID是否已处理”判定新增（更快，满足你每日执行的节奏）
    print("\n正在从视频列表中查找新内容（仅按ID判定）...")
    new_video_links = []
    for link in video_links:
        vid = get_video_id(link)
        if not vid or vid in skip_ids:
            continue
        new_video_links.append(link)

    if not new_video_links:
        print("\n没有发现需要处理的新视频。程序退出。")
        return

    print(f"\n共发现 {len(new_video_links)} 个新视频。")

    # 反转列表，确保从最旧的视频开始处理，使得最新的视频获得最大的序号
    new_video_links.reverse()
    print("已将视频列表反转，将从最旧的视频开始处理。")
    
    # 确定新文件的起始编号
    next_file_index = get_next_file_index(args.output_dir)
    print(f"将从序号 {next_file_index:04d} 开始为新文件命名。")

    total_new_videos = len(new_video_links)
    for current_progress, link in enumerate(new_video_links):
        video_id = get_video_id(link)
        # 视频ID在此处一定存在且是新的，因为前面已经筛选过

        print(f"\n正在处理第 {current_progress + 1}/{total_new_videos} 个新视频: {link}")
        
        # 1. 使用 yt-dlp 获取原始标题
        display_title = get_video_title(link)
        if display_title:
            sanitized_title = sanitize_filename(display_title)
        else:
            print(f"--> 警告: 无法获取视频原始标题。将使用视频 ID '{video_id}' 作为备用。")
            display_title = f"视频ID: {video_id}"
            sanitized_title = video_id

        # 2. 获取文稿
        transcript_text = None
        is_from_asr = False
        
        try:
            # 优先尝试获取官方字幕
            transcript_text = fetch_youtube_transcript_text(video_id)
            print(f"成功获取官方文稿。")

        except Exception as e:
            print(f"无法获取官方文稿: {str(e).strip()}")
            # 官方文稿获取失败，启动 ASR 备用方案
            base_filename_for_audio = f"temp_audio_{video_id}"
            transcript_text = transcribe_audio_fallback(link, args.output_dir, base_filename_for_audio, args) # transcript_text can now be string, None, or "permanent_failure"
            if transcript_text and transcript_text != "permanent_failure":
                is_from_asr = True

        # 3. 如果成功获取文稿，则继续处理
        if transcript_text and transcript_text != "permanent_failure":
            ai_summary = None
            if args.correct and args.summarize:
                # 校正与简介/话题生成并行执行，避免串行等待两次 LLM 往返
                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut_correct = pool.submit(correct_transcript_with_deepseek, transcript_text)
                    fut_summary = pool.submit(generate_ai_summary, transcript_text)
                    transcript_text = fut_correct.result()
                    ai_summary = fut_summary.result()
            else:
                if args.correct:
                    transcript_text = correct_transcript_with_deepseek(transcript_text)
                if args.summarize:
                    ai_summary = generate_ai_summary(transcript_text)

            # 5. 构建基础 Markdown 内容
            filename = f"{str(next_file_index).zfill(4)}_{sanitized_title}.md"
            transcript_file_path = os.path.join(args.output_dir, filename)
            
            markdown_content = f"# {display_title}\n\n"
            markdown_content += "**原始链接:** （已隐藏）\n\n"

            # 6. 如果已生成 AI 简介和话题，则插入
            if ai_summary:
                summary_section = "---\n\n"
                if ai_summary.get("description"):
                    summary_section += f"## 简介\n\n{ai_summary['description']}\n\n"
                if ai_summary.get("tags"):
                    summary_section += f"## 话题\n\n"
                    for tag in ai_summary['tags']:
                        hashtag = tag.replace(' ', '')
                        summary_section += f"- #{hashtag}\n"
                    summary_section += "\n"
                summary_section += "---\n\n"
                
                # 将AI生成的部分插入到链接和文稿之间
                markdown_content += summary_section

            # 7. 添加 ASR 注意事项和文稿正文
            if is_from_asr:
                markdown_content += f"> **注意**: 本文稿由 `{args.asr}` 语音识别生成，可能存在错误。\n\n"

            markdown_content += transcript_text
            
            with open(transcript_file_path, 'w', encoding='utf-8') as f:
                f.write(markdown_content)
            print(f"成功保存文稿: {filename}")

            # 记录已处理的ID并递增文件序号
            with open(processed_log_path, 'a', encoding='utf-8') as f:
                f.write(f"{video_id}\n")
            next_file_index += 1
        else:
            # 永久性失败或临时性失败
            if transcript_text == "permanent_failure":
                print(f"处理失败，检测到永久性错误: {link}")
                # 将失败的ID记录下来，下次不再尝试
                with open(failed_log_path, 'a', encoding='utf-8') as f:
                    f.write(f"{video_id}\n")
                print(f"--> 已将失败的视频ID '{video_id}' 记录到失败日志中。")
            else: # transcript_text is None
                print(f"处理失败，检测到临时性错误，将可重试: {link}")

    # 本方案不再记录日期文件，新增判定完全基于 ID 集合。

    # 如果指定了 --auto-commit，则在最后调用外部脚本执行 Git 操作
    if args.auto_commit:
        print("\n-----------------------------------------")
        print("🚀 检测到 --auto-commit，准备调用提交脚本...")
        
        commit_script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'auto_commit.sh')
        
        if not os.path.exists(commit_script_path):
            print(f"错误: 提交脚本 'auto_commit.sh' 未在目录中找到。")
            return

        try:
            # 执行外部的提交脚本
            result = subprocess.run([commit_script_path], check=True, capture_output=True, text=True)
            # 打印提交脚本的输出
            print(result.stdout)
        except FileNotFoundError:
            print(f"\n错误: 无法执行 '{commit_script_path}'。请确保它有执行权限 (chmod +x auto_commit.sh)。")
        except subprocess.CalledProcessError as e:
            print(f"\n错误: Git 同步脚本执行失败。")
            print(f"  返回码: {e.returncode}")
            print(f"  --- 脚本标准输出 ---\n{e.stdout.strip()}")
            print(f"  --- 脚本错误输出 ---\n{e.stderr.strip()}")
        except Exception as e:
            print(f"\n一个未知错误导致 Git 同步失败: {e}")

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="下载 YouTube 视频的文稿。")
    parser.add_argument("youtube_url", help="YouTube 视频、播放列表或频道的 URL。")
    parser.add_argument(
        '--output_dir', 
        type=str, 
        default='transcripts', 
        help='保存文稿文件的目录路径 (默认为: transcripts)。'
    )
    parser.add_argument(
        '--asr',
        type=str,
        default='funasr',
        choices=['funasr', 'whisper'],
        help='选择使用的语音识别引擎 (默认为: funasr)。'
    )
    parser.add_argument(
        '--whisper_model',
        type=str,
        default='medium',
        choices=['tiny', 'base', 'small', 'medium', 'large-v3'],
        help='当选择 whisper 引擎时，指定使用的模型大小 (默认为: medium)。'
    )
    
    # 新增的参数
    parser.add_argument('--auto-commit', action='store_true', help='在脚本成功执行后，调用 auto_commit.sh 脚本进行提交。')
    parser.add_argument('--summarize', action='store_true', help='使用 DeepSeek API 基于文稿内容生成简介和话题。')
    parser.add_argument('--correct', action='store_true', help='在生成摘要之前，对文稿进行错别字校正。')
    parser.add_argument('--candidate-size', type=int, default=20, help='快速模式下抓取的最新候选视频数量（默认20）。')

    args = parser.parse_args()
    main(args)
