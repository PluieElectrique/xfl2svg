_ACTIVE_XFL_READER = None

import struct as _struct, zlib as _zlib, base64 as _b64

import struct as _struct, zlib as _zlib, base64 as _b64

def _decode_xfl_bitmap(xfl_obj, doc_root, lib_name):
    z_file = next(v for v in vars(xfl_obj).values() if hasattr(v, "read"))
    if not hasattr(z_file, "_bmp_cache"):
        z_file._bmp_cache = {}
        for el in doc_root.iter():
            if el.tag.endswith("DOMBitmapItem"):
                nm = el.attrib.get("name")
                hr = el.attrib.get("bitmapDataHRef")
                if nm and hr:
                    z_file._bmp_cache[nm] = hr
    hr = z_file._bmp_cache.get(lib_name)
    if not hr:
        return None
    data = z_file.read(f"bin/{hr}")
    if data[:3] == bytes([0xFF, 0xD8, 0xFF]):
        w = h = 512
        i = 2
        while i < len(data) - 9:
            if data[i] == 0xFF and data[i+1] in (0xC0, 0xC1, 0xC2):
                h, w = _struct.unpack(">HH", data[i+5:i+9])
                break
            if data[i] == 0xFF and data[i+1] != 0xFF:
                seg_len = _struct.unpack(">H", data[i+2:i+4])[0]
                i += 2 + seg_len
            else:
                i += 1
        return "image/jpeg", _b64.b64encode(data).decode(), w, h
    stride, w, h = _struct.unpack_from("<HHH", data, 2)
    payload = data[26:]
    try:
        raw = _zlib.decompress(payload)
    except Exception:
        raw = payload
    rows = []
    for y in range(h):
        row = bytearray(raw[y * stride : y * stride + w * 4])
        for x in range(0, w * 4, 4):
            a, r, g, b = row[x], row[x+1], row[x+2], row[x+3]
            if a and a < 255:
                r, g, b = min(255, int(r*255/a)), min(255, int(g*255/a)), min(255, int(b*255/a))
            row[x], row[x+1], row[x+2], row[x+3] = r, g, b, a
        rows.append(bytes([0]) + bytes(row))
    def chunk(tag, d):
        return _struct.pack(">I", len(d)) + tag + d + _struct.pack(">I", _zlib.crc32(tag + d) & 0xffffffff)
    ihdr = _struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    sig = bytes([137, 80, 78, 71, 13, 10, 26, 10])
    png = sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", _zlib.compress(b"".join(rows), 6)) + chunk(b"IEND", b"")
    return "image/png", _b64.b64encode(png).decode(), w, h

from copy import deepcopy
from functools import lru_cache
import re
import warnings
import xml.etree.ElementTree as ET

from xfl2svg.color_effect import ColorEffect
from xfl2svg.shape import xfl_domshape_to_svg
from xfl2svg.util import get_matrix, IDENTITY_MATRIX, unescape_entities


# SVG 1.1 requires that we use the `xlink` namespace for `href`. SVG 2 doesn't,
# but it's not well supported yet. See:
# https://nikosandronikos.github.io/svg2-info/svg2-feature-support/
HREF = ET.QName("http://www.w3.org/1999/xlink", "href")
# This ensures that the namespace will be declared as `xmlns:xlink`, rather
# than the unnamed `xmlns:ns0`.
ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")


class SvgRenderer:
    """Render SVGs from XFL."""

    # Cache the most recently used frame of a layer for faster frame lookups
    LAST_USED_FRAME = ET.QName("xfl2svg", "lastUsedFrame")

    def __init__(self, xfl_reader, TIMELINE_CACHE=8192):
        self.xfl_reader = xfl_reader
        global _ACTIVE_XFL_READER; _ACTIVE_XFL_READER = xfl_reader
        # TODO: Don't use lru_cache on a method, as it creates a reference
        # cycle. This means SvgRenderer can only be cleaned up by GC.
        self._render_timeline = lru_cache(maxsize=TIMELINE_CACHE)(self._render_timeline)

    def render(self, timeline_name, frame_idx, width, height, type="symbol", copy=True):
        """Render a timeline to SVG.

        This is the main interface of SvgRenderer.

        Args:
            timeline_name: Timeline name (with entities unescaped)
            frame_idx: Frame to render
            width: Width of resulting SVG
            height: Height of resulting SVG
            type: Whether this timeline is a "symbol" or "scene"
            copy: If True, return a copy of the SVG. This protects the internal
                  cache from modifications. If you don't plan to modify any
                  elements, set `copy=False` for better performance.

        Returns:
            SVG ElementTree
        """
        defs, body = self._render_timeline(
            timeline_name, frame_idx, ColorEffect(), False, type
        )

        svg = ET.Element(
            "svg",
            {
                # `xmlns:xlink` is automatically added if any element uses
                # `xlink:href`. We don't explicitly use the SVG namespace,
                # though, so we need to add it here.
                "xmlns": "http://www.w3.org/2000/svg",
                "version": "1.1",
                "preserveAspectRatio": "none",
                "x": "0px",
                "y": "0px",
                "width": f"{width}px",
                "height": f"{height}px",
                "viewBox": f"0 0 {width} {height}",
            },
        )

        defs_element = ET.SubElement(svg, "defs")
        defs_element.extend(defs.values())
        svg.extend(body)

        if copy:
            svg = deepcopy(svg)

        return ET.ElementTree(svg)

    def _render_timeline(
        self, name, frame_idx, color_effect, inside_mask, type="symbol"
    ):
        """Render a timeline.

        Args:
            name: Timeline name (with entities unescaped)
            frame_idx: Frame to render
            color_effect: Color effect to apply to filled shapes. Ignored if
                          `inside_mask` is True
            inside_mask: If True, all filled shapes are set to #FFFFFF so that
                         the resulting mask is fully transparent
            type: Whether this timeline is a "symbol" or "scene"

        Returns a tuple:
            defs: {element id: SVG element that goes in <defs>}
            body: List of SVG elements
        """
        id_name = re.sub(r"[^A-Za-z0-9]", "_", name)

        id = f"{id_name}_{frame_idx}"
        if inside_mask:
            id = "Mask_" + id

        defs = {}
        body = []

        layers = self.xfl_reader.get_timeline(name, type).layers

        mask_is_active = False
        # Process layers from back to front
        for layer_idx, layer in reversed(list(enumerate(layers))):
            layer_type = layer.get("layerType")
            if layer_type == "guide":
                continue
            elif layer_type == "mask":
                # End the mask we started earlier
                mask_is_active = False
                continue
            elif layer_type in ["folder", None]:
                pass
            else:
                warnings.warn(f"Unknown layer type: {layer_type}")

            # Check if we need to start a mask
            if not mask_is_active:
                mask_idx = layer.get(self.xfl_reader.MASK_START)
                if mask_idx is not None:
                    mask_is_active = True
                    mask_id = f"Mask_{id}_{layer_idx}"

                    d, b = self._render_layer(
                        layers[mask_idx],
                        frame_idx,
                        # Animate appends "_MASK" for direct descendants of the
                        # mask layer.
                        mask_id + "_MASK",
                        color_effect,
                        inside_mask=True,
                    )
                    defs.update(d)
                    mask = ET.Element("mask", {"id": mask_id})
                    mask.extend(b)
                    # Animate puts masks in the body, but we can dedup by
                    # putting them in <defs>
                    defs[mask_id] = mask

                    # Apply mask. We will end it by setting `mask_is_active` to
                    # False when we hit the actual mask layer.
                    g = ET.Element("g", {"mask": f"url(#{mask_id})"})
                    body.append(g)

            d, b = self._render_layer(
                layer, frame_idx, f"{id}_Layer{layer_idx}", color_effect, inside_mask
            )
            defs.update(d)
            if mask_is_active:
                # Add elements into the <mask> element
                body[-1].extend(b)
            else:
                # Add elements into the body list
                body.extend(b)

        return defs, body

    def _render_layer(self, layer, frame_idx, id, color_effect, inside_mask):
        """Render a layer.

        Args:
            layer: <DOMLayer> element
            frame_idx: Frame to render
            id: ID for this layer
            color_effect: Color effect to apply to filled shapes. Ignored if
                          `inside_mask` is True
            inside_mask: If True, all filled shapes are set to #FFFFFF so that
                         the resulting mask is fully transparent

        Returns a tuple:
            defs: {element id: SVG element that goes in <defs>}
            body: List of SVG elements
        """
        # Ignore layers that are empty or too short
        if len(layer) == 0 or frame_idx >= layer[0].get(self.xfl_reader.LAYER_LEN):
            return {}, []

        # The <frames> element contains <DOMFrame> children
        frames = layer[0]
        # Caching the last used frame makes searching more complicated, but
        # we'll perform a lot of .get() lookups if we don't, which is slow.
        i = frames.get(self.LAST_USED_FRAME, 0)
        while True:
            frame = frames[i]
            index = int(frame.get("index"))
            if frame_idx < index:
                i -= 1
                continue
            duration = int(frame.get("duration", 1))
            if index <= frame_idx < index + duration:
                frame_offset = frame_idx - index
                break
            else:
                i += 1

        frames.set(self.LAST_USED_FRAME, i)

        # TODO: Handle tweens here. Requires comparing successive keyframes,
        # calculating the transformation based on the frame offset, and
        # applying it.

        defs = {}
        body = []

        # <elements> is usually the last child of <DOMFrame>, but not always.
        # Using .find() would be cleaner, but it's much slower than this
        elements_idx = -1
        while not frame[elements_idx].tag.endswith("elements"):
            elements_idx -= 1

        frame_ce = color_effect
        if not inside_mask:
            fc = frame.find("{*}frameColor")
            if fc is not None and len(fc):
                frame_ce = frame_ce @ ColorEffect.from_xfl(fc[0])
        ff = frame.find("{*}frameFilters") if not inside_mask else None
        blur_filter_id = None
        if ff is not None:
            bf = next((el for el in ff if el.tag.endswith("BlurFilter")), None)
            if bf is not None:
                bx = float(bf.get("blurX", 0)) / 2.0
                by = float(bf.get("blurY", 0)) / 2.0
                if bx > 0 or by > 0:
                    blur_filter_id = f"Blur_{str(bx).replace(".", "_")}_{str(by).replace(".", "_")}"
                    f_el = ET.Element("filter", {"id": blur_filter_id, "x": "-50%", "y": "-50%", "width": "200%", "height": "200%"})
                    ET.SubElement(f_el, "feGaussianBlur", {"stdDeviation": f"{bx} {by}"})
                    defs[blur_filter_id] = f_el
        for element_idx, element in enumerate(frame[elements_idx]):
            d, b = self._render_element(
                element, f"{id}_{element_idx}", frame_offset, frame_ce, inside_mask
            )
            defs.update(d)
            body.extend(b)

        if blur_filter_id is not None and body:
            g_blur = ET.Element("g", {"filter": f"url(#{blur_filter_id})"})
            g_blur.extend(body)
            body = [g_blur]
        return defs, body

    def _render_element(self, element, id, frame_offset, color_effect, inside_mask):
        """Render an element.

        Args:
            element: A child of the <elements> element
            id: ID for this element
            frame_offset: Frame offset from the start of the current keyframe
            color_effect: Color effect to apply to filled shapes. Ignored if
                          `inside_mask` is True
            inside_mask: If True, all filled shapes are set to #FFFFFF so that
                         the resulting mask is fully transparent

        Returns a tuple:
            defs: {element id: SVG element that goes in <defs>}
            body: List of SVG elements
        """
        if element.tag.endswith("DOMSymbolInstance"):
            if element.get("symbolType") != "graphic":
                # TODO: Some symbols have no symbol type and `blendMode="layer"` instead?
                warnings.warn(f"Unknown symbol type: {element.get('symbolType')}")

            # If present, the <color> element will be the last child
            if not inside_mask and element[-1].tag.endswith("color"):
                # A <color> element contains 1 <Color> child
                color_effect = color_effect @ ColorEffect.from_xfl(element[-1][0])

            defs, body = self._render_timeline(
                unescape_entities(element.get("libraryItemName")),
                self._get_loop_frame(element, frame_offset),
                color_effect,
                inside_mask,
            )
        elif element.tag.endswith("DOMShape"):
            defs, body = self._handle_domshape(element, id, color_effect, inside_mask)
        elif element.tag.endswith("DOMBitmapInstance"):
            res = _decode_xfl_bitmap(self.xfl_reader.xfl, self.xfl_reader.document, element.get("libraryItemName"))
            if res is None:
                return {}, []
            mime, b64, w, h = res
            defs = {}
            img_el = ET.Element("image", {
                HREF: f"data:{mime};base64,{b64}",
                "width": str(w),
                "height": str(h),
            })
            body = [img_el]
        elif element.tag.endswith("DOMGroup"):
            # The last child of a <DOMGroup> is always <members>
            children = element[-1]
            defs = {}
            body = []
            for child_idx, child in enumerate(children):
                d, b = self._render_element(
                    child,
                    # Only add "MEMBER" to the ID when necessary (i.e. there
                    # are at least two children). Animate usually follows this
                    # rule, but sometimes it doesn't, and I don't know why.
                    f"{id}_MEMBER_{child_idx}" if len(children) > 1 else id,
                    frame_offset,
                    color_effect,
                    inside_mask,
                )
                defs.update(d)
                body.extend(b)
        else:
            tag = element.tag.split("}")[1]
            warnings.warn(f"Unknown element type: {tag}")
            return {}, []

        # For some reason, DOMGroup matrices are redundant and must be ignored.
        if not element.tag.endswith("DOMGroup"):
            matrix = get_matrix(element)
            # Don't output identity matrices to reduce identation and save space
            if matrix is not None and matrix != IDENTITY_MATRIX:
                matrix = ", ".join(matrix)
                transform = ET.Element("g", {"transform": f"matrix({matrix})"})
                transform.extend(body)
                body = [transform]

        return defs, body

    def _handle_domshape(self, domshape, id, color_effect, inside_mask):
        """Convert an XFL <DOMShape> to SVG.

        Args:
            domshape: <DOMShape> element
            id: ID for this element
            color_effect: Color effect to apply to filled shapes. Ignored if
                          `inside_mask` is True
            inside_mask: If True, all filled shapes are set to #FFFFFF so that
                         the resulting mask is fully transparent

        Returns a tuple:
            defs: {element id: SVG element that goes in <defs>}
            body: List of SVG elements
        """
        defs = {}
        body = []

        fill_g, stroke_g, extra_defs = xfl_domshape_to_svg(domshape, inside_mask)
        defs.update(extra_defs)

        if fill_g is not None:
            fill_id = f"{id}_FILL"
            fill_g.set("id", fill_id)
            defs[fill_id] = fill_g

            fill_use = ET.Element("use", {HREF: "#" + fill_id})
            if not inside_mask and not color_effect.is_identity():
                if (color_effect.r_mult == color_effect.g_mult == color_effect.b_mult == 1.0
                    and color_effect.r_add == color_effect.g_add == color_effect.b_add == color_effect.a_add == 0):
                    fill_use.set("opacity", str(color_effect.a_mult))
                else:
                    defs[color_effect.id] = color_effect.to_svg()
                    fill_use.set("filter", f"url(#{color_effect.id})")
            body.append(fill_use)

        if stroke_g is not None:
            stroke_id = f"{id}_STROKE"
            stroke_g.set("id", stroke_id)
            defs[stroke_id] = stroke_g

            body.append(ET.Element("use", {HREF: "#" + stroke_id}))

        return defs, body

    def _get_loop_frame(self, instance, frame_offset):
        """Calculate the frame to use for a symbol instance given the offset.

        Args:
            instance: <DOMSymbolInstance> element
            frame_offset: Frame offset from the start of the current keyframe

        Returns:
            Frame index
        """
        first_frame = int(instance.get("firstFrame", 0))
        if "lastFrame" in instance:
            last_frame = int(instance.get("lastFrame"))
            loop_length = last_frame - first_frame + 1
        else:
            last_frame = self.xfl_reader.get_timeline(
                unescape_entities(instance.get("libraryItemName"))
            ).last_frame
            loop_length = last_frame + 1

        loop_type = instance.get("loop", "single frame")

        if loop_type == "single frame":
            return first_frame
        elif loop_type == "loop":
            # In some cases, first_frame >= loop_length, so we can't use
            # `first_frame + (frame_offset % loop_length)`.
            return (first_frame + frame_offset) % loop_length
        elif loop_type == "play once":
            return min(first_frame + frame_offset, last_frame)
        elif loop_type == "loop reverse":
            return (first_frame - frame_offset) % loop_length
        else:
            raise Exception(f"Unknown loop type: {loop_type}")