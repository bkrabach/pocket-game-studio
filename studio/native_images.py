"""Inspect bounded existing workspace images without invoking a renderer.

PNG checks reuse the capture validator. JPEG/WebP validation covers container,
marker structure and declared dimensions; it is not an entropy-codec decoder.
The exact original bytes are returned, with no resize or pixel modification.
"""
import hashlib
import os
from pathlib import Path
import stat
import struct
import time

from handheld.native_frames import png_dimensions
from handheld.renderer_frames import rgba_buffer_size

MAX_IMAGE_BYTES = 8 * 1024 * 1024
DIMENSION_GUIDANCE = ('Image inspection supports dimensions up to 4096 per side and 4,194,304 pixels. '
                      'Use project_run to create a smaller preview, keeping the full source asset intact.')


def validate_dimensions(width, height):
    try:
        rgba_buffer_size(width, height)
    except ValueError as error:
        raise ValueError(DIMENSION_GUIDANCE) from error


def jpeg_dimensions(data):
    position, dimensions, scans, entropy = 2, None, 0, 0
    component_ids = set()
    while position < len(data):
        if data[position] != 255:
            raise ValueError('Invalid JPEG marker structure')
        while position < len(data) and data[position] == 255: position += 1
        if position >= len(data): break
        marker = data[position];position += 1
        if marker == 0xD9:
            if position != len(data) or dimensions is None or not scans or not entropy:
                raise ValueError('JPEG image is incomplete or has trailing data')
            return dimensions
        if marker in (0, 0xD8) or 0xD0 <= marker <= 0xD7:
            raise ValueError('Invalid standalone JPEG marker')
        if marker == 1: continue
        if position + 2 > len(data): break
        length = int.from_bytes(data[position:position+2], 'big')
        if length < 2 or position + length > len(data): break
        payload = data[position+2:position+length]
        position += length
        if marker in (0xC0,0xC1,0xC2):
            if dimensions is not None or len(payload)<6:
                raise ValueError('Invalid JPEG frame header')
            precision,height,width,components=struct.unpack('>BHHB',payload[:6])
            if precision != 8 or components not in (1,3,4) or len(payload)!=6+components*3:
                raise ValueError('Use an 8-bit grayscale, RGB or CMYK JPEG image')
            component_ids = set(payload[6::3])
            if len(component_ids) != components:
                raise ValueError('JPEG frame has duplicate color components')
            validate_dimensions(width,height)
            dimensions=width,height
        elif 0xC0 <= marker <= 0xCF and marker not in (0xC4,0xC8,0xCC):
            raise ValueError('This JPEG coding mode is unsupported; export a standard still image')
        elif marker == 0xDA:
            if (dimensions is None or not payload or not 1 <= payload[0] <= len(component_ids)
                    or len(payload)!=4+payload[0]*2):
                raise ValueError('Invalid JPEG scan header')
            scan_ids = payload[1:1+payload[0]*2:2]
            if len(set(scan_ids)) != len(scan_ids) or not set(scan_ids).issubset(component_ids):
                raise ValueError('JPEG scan names invalid color components')
            scans += 1
            start=position
            while position < len(data):
                if data[position] != 255:
                    entropy+=1;position+=1;continue
                following=position+1
                while following < len(data) and data[following]==255: following+=1
                if following>=len(data):position=len(data);break
                if data[following]==0 or 0xD0<=data[following]<=0xD7:
                    entropy+=following-position+1;position=following+1
                else:break
            if position==start:
                raise ValueError('JPEG scan contains no encoded image data')
    raise ValueError('JPEG image is truncated or missing its end marker')


def webp_dimensions(data):
    if len(data)<20 or data[8:12]!=b'WEBP' or int.from_bytes(data[4:8],'little')+8!=len(data):
        raise ValueError('Invalid or truncated WebP RIFF container')
    position,canvas,dimensions,bitstreams=12,None,None,0
    while position<len(data):
        if position+8>len(data):raise ValueError('Truncated WebP chunk header')
        kind=data[position:position+4];length=int.from_bytes(data[position+4:position+8],'little')
        end=position+8+length
        if end+(length&1)>len(data):raise ValueError('Truncated WebP chunk')
        payload=data[position+8:end]
        if length&1 and data[end]!=0:raise ValueError('Invalid WebP chunk padding')
        if kind==b'VP8X':
            if position!=12 or length!=10 or canvas is not None or payload[0]&0xC1 or payload[1:4]!=b'\0\0\0':
                raise ValueError('Invalid WebP extended header')
            if payload[0]&2:raise ValueError('Animated WebP is not a still image; export a frame to inspect')
            canvas=(int.from_bytes(payload[4:7],'little')+1,int.from_bytes(payload[7:10],'little')+1)
            validate_dimensions(*canvas)
        elif kind in (b'ANIM',b'ANMF'):
            raise ValueError('Animated WebP is not a still image; export a frame to inspect')
        elif kind==b'VP8 ':
            if length<=10 or payload[0]&1 or payload[3:6]!=b'\x9d\x01\x2a':
                raise ValueError('Invalid WebP VP8 still-image header')
            dimensions=(int.from_bytes(payload[6:8],'little')&0x3FFF,int.from_bytes(payload[8:10],'little')&0x3FFF)
            bitstreams+=1
        elif kind==b'VP8L':
            if length<=5 or payload[0]!=0x2F:
                raise ValueError('Invalid WebP lossless header')
            bits=int.from_bytes(payload[1:5],'little')
            if bits>>29:raise ValueError('Unsupported WebP lossless version')
            dimensions=((bits&0x3FFF)+1,((bits>>14)&0x3FFF)+1)
            bitstreams+=1
        position=end+(length&1)
    if bitstreams!=1 or dimensions is None or canvas not in (None,dimensions):
        raise ValueError('WebP canvas and still-image data do not agree')
    validate_dimensions(*dimensions)
    return dimensions


def inspect_bytes(data):
    if not data or len(data)>MAX_IMAGE_BYTES:
        raise ValueError('Choose a nonempty image up to 8 MiB')
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        try:
            dimensions=png_dimensions(data)
        except ValueError as error:
            raise ValueError(DIMENSION_GUIDANCE) from error
        except RuntimeError as error:
            raise ValueError(str(error).replace('The engine capture', 'This project image')) from error
        return 'image/png',dimensions,'PNG chunks, bounded image-data decompression and row-filter validation'
    if data.startswith(b'\xff\xd8'):
        return 'image/jpeg',jpeg_dimensions(data),'JPEG marker structure and dimensions; entropy decoding not performed'
    if data.startswith(b'RIFF'):
        return 'image/webp',webp_dimensions(data),'WebP container and bitstream headers; entropy decoding not performed'
    raise ValueError('Choose a PNG, JPEG or still WebP image; this file has no supported image signature')


def read_image(workspace, name, *, project_id):
    """Read a stable regular file through non-following directory descriptors."""
    if not isinstance(name,str) or not name or '\0' in name or Path(name).is_absolute():
        raise ValueError('Use an image path relative to the selected project')
    root=Path(workspace).resolve(strict=True)
    path=(root/name).resolve(strict=True)
    if path==root or not path.is_relative_to(root):
        raise ValueError('This image is outside the selected project')
    relative=path.relative_to(root)
    directory=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
    descriptor=None
    try:
        for part in relative.parts[:-1]:
            child=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC,dir_fd=directory)
            os.close(directory);directory=child
        descriptor=os.open(relative.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC,dir_fd=directory)
        before=os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):raise ValueError('Choose a regular image file, not a directory or device')
        if not 0<before.st_size<=MAX_IMAGE_BYTES:raise ValueError('Choose a nonempty image up to 8 MiB')
        with os.fdopen(descriptor,'rb',closefd=False) as stream:data=stream.read(MAX_IMAGE_BYTES+1)
        after=os.fstat(descriptor)
        current=os.stat(relative.name,dir_fd=directory,follow_symlinks=False)
        stable=lambda row:(row.st_dev,row.st_ino,row.st_size,row.st_mtime_ns,row.st_ctime_ns)
        if stable(before)!=stable(after) or stable(after)!=stable(current) or len(data)!=after.st_size:
            raise ValueError('The image changed while being read; wait for the job to finish and retry')
    finally:
        if descriptor is not None:os.close(descriptor)
        os.close(directory)
    mime,(width,height),validation=inspect_bytes(data)
    return {'project_id':str(project_id),'path':relative.as_posix(),'requested_path':name,
            'sha256':hashlib.sha256(data).hexdigest(),'bytes':len(data),'mime_type':mime,
            'width':width,'height':height,'file_modified_ns':after.st_mtime_ns,'read_at':time.time(),
            'source':'project_workspace_file','validation':validation,
            'provenance':{'workspace':'editable','production_method':'unknown','captured_at':None,
                          'render_capture_verified':False,'physical_panel_verified':False},
            'images':[{'data':data,'mime_type':mime}]}
