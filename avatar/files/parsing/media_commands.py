"""Bounded subprocess commands shared by file readers."""
import json
import subprocess
from fastapi import HTTPException
from avatar.core.config import ROOT


def command(args, *, timeout=90):
    try:
        if args[0] in ('ffmpeg','ffprobe'):
            args=[args[0],'-max_alloc','67108864','-format_whitelist','mov,mp3,wav,ogg,flac,matroska,webm',*args[1:]]
        return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=True, cwd=ROOT).stdout
    except (subprocess.SubprocessError, OSError) as error:
        if args[1:2]==['-m']:
            detail='文档解析失败或超时，请检查转换工具、文件格式或拆分文档后重试'
            if isinstance(error,subprocess.CalledProcessError):
                try:detail=json.loads(error.output).get('error') or detail
                except (ValueError,TypeError):pass
            raise HTTPException(422,detail) from None
        raise HTTPException(422, '媒体解析失败或超时，请转换为普通音视频格式后重试') from None


def probe(path):
    raw = command(['ffprobe','-v','error','-protocol_whitelist','file,pipe','-show_entries',
                   'format=duration:stream=codec_type','-of','json',str(path)],timeout=20)
    try:
        info=json.loads(raw); duration=float(info['format']['duration'])
        if not 0 < duration <= 600:raise ValueError()
        types={s['codec_type'] for s in info.get('streams',[])}
        if not types & {'audio','video'}:raise ValueError()
        return duration, types
    except (ValueError, KeyError, TypeError):
        raise HTTPException(422, '单份音视频需为有效的 10 分钟以内素材') from None
