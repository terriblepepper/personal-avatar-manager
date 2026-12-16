# 模块说明：将已授权的图片原件转为有限 JPEG 视觉输入，不执行 OCR、不保存额外副本。
import io
import warnings
import base64
from PIL import Image,ImageOps,UnidentifiedImageError
from fastapi import HTTPException

MAX_JPEG_BYTES = 1024**2
EMBEDDING_IMAGE_BYTES = 512*1024


# 职责：统一聊天上传和个人资料图片的视觉编码，限制像素、尺寸和输出体积，剥离原 EXIF。
# 输入：source 为已完成归属校验的路径或二进制流；动图仅处理首帧。
# 结果与约束：默认返回最大 1 MiB JPEG，嵌入输入限定 512 KiB；不修改原件，坏图返回 415。
def jpeg_bytes(source, *, max_bytes=MAX_JPEG_BYTES):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error',Image.DecompressionBombWarning)
            with Image.open(source) as image:
                if image.width*image.height>16000000:raise ValueError()
                image.seek(0);image=ImageOps.exif_transpose(image).convert('RGB');image.thumbnail((1600,1600))
                for size,quality in ((1600,85),(1024,75),(768,65),(512,55),(320,45)):
                    image.thumbnail((size,size))
                    result=io.BytesIO();image.save(result,format='JPEG',quality=quality)
                    if result.tell()<=max_bytes:return result.getvalue()
                raise ValueError()
    except (ValueError,OSError,UnidentifiedImageError,Image.DecompressionBombError,Image.DecompressionBombWarning):
        raise HTTPException(415,'图片损坏或超过视觉处理限制，请缩小后重新上传') from None


def image_embedding(source, *, max_bytes=EMBEDDING_IMAGE_BYTES):
    data=jpeg_bytes(source,max_bytes=max_bytes)
    url='data:image/jpeg;base64,'+base64.b64encode(data).decode()
    return {'content':[{'type':'image_url','image_url':{'url':url}}]}


def image_input(path):
    return image_embedding(path)
