"""Isolate OCR and optional visual sampling for near-empty Soul PDFs."""
import base64
import io
import json
import resource
import subprocess
import sys
from pathlib import Path
from fastapi import HTTPException
from PIL import Image
from avatar.files.parsing.document_images import pdf_image
from avatar.files.parsing.ocr import pdf_page_text


def samples(path, pages, vision):
    parts=[]
    for page in pages[:3]:
        try:
            text=pdf_page_text(path,page-1)
        except (OSError,ValueError,subprocess.SubprocessError):
            text=''
        if text:
            parts.append({'page':page,'text':f'第 {page} 页 OCR（可能有误）：'+text[:8000]})
        elif vision:
            try:
                data=pdf_image(path,page)
                with Image.open(io.BytesIO(data)) as preview:
                    if all(low==high for low,high in preview.convert('RGB').getextrema()):
                        continue
            except (OSError,ValueError,subprocess.SubprocessError,HTTPException):
                continue
            parts.append({'page':page,'text':f'仅概括第 {page} 页可见信息，指出不确定性。',
                          'images':[{'mime_type':'image/jpeg','data':base64.b64encode(data).decode()}]})
    return parts


if __name__=='__main__':
    resource.setrlimit(resource.RLIMIT_AS,(1024**3,1024**3))
    resource.setrlimit(resource.RLIMIT_CPU,(45,45))
    print(json.dumps(samples(Path(sys.argv[1]),json.loads(sys.argv[2]),sys.argv[3]=='vision'),ensure_ascii=False))
