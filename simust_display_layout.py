"""Shared ring layout for waiting overlays and coach results videos.

Waiting and results use the same center and size so the 14-slice strip
does not jump up or down when processing finishes.
Rings are 30% smaller than the previous 90px / 22px results charts.
"""

import ast
import os

CHART_CENTER_Y = 140
# Per-video results, the logo, and the processing rings share this drop.
# 0.10 is 10% higher than the previous 0.20 drop.
RESULTS_BAND_DROP = 0.10
RING_RADIUS = 63
RING_THICKNESS = 15

# Screen 2 is 3840×512. Fourteen frames fill that width.
# Each field is named 1–6. A is the left half, B the right half.
# Empty places stay between 3 and 4 on both fields.
# A1 was cabinet 12, A2=13, A3=14, A4=2, A5=3, A6=4.
# B1 was cabinet 5, B2=6, B3=7, B4=9, B5=10, B6=11.
CABINET_WIDTH = 254
CABINET_HEIGHT = 512
DISPLAY_SLICE_ORDER = [
    "A1", "A2", "A3", None, "A4", "A5", "A6",
    "B1", "B2", "B3", None, "B4", "B5", "B6",
]
EMPTY_DISPLAY_SLICES = set()
SLICE_COUNT = len(DISPLAY_SLICE_ORDER)
COACH_BAND_WIDTH = 3840
COACH_BAND_HEIGHT = CABINET_HEIGHT

# Width of the rectangle drawn in screen_offset_gui.py. Display content uses this
# so pictures stay inside the cabinet the calibrator already checked.
CONTENT_WIDTH_RATIO = 0.92

# Bottom 10% of each cabinet screen stays unused. Content is scaled into the top 90%.
SCREEN_BOTTOM_UNUSED = 0.10


def usable_screen_height(height: int) -> int:
    """Pixel height left after the unused bottom band."""
    return max(1, int(round(int(height) * (1.0 - float(SCREEN_BOTTOM_UNUSED)))))

# Extra nudge after the 254px grid. Negative x moves left. Negative y moves up.
# Field B uses the same nudge pattern as Field A so Foundation pass images
# (and other scaled content) render at the same size on both halves.
# BEGIN GENERATED OFFSETS
SCREEN_CONTENT_OFFSET = {
    "A1": -10,
    "A2": -29,
    "A3": -46,
    "A4": -16,
    "A5": -34,
    "A6": -56,
    "B1": -68,
    "B2": -91,
    "B3": -114,
    "B4": -80,
    "B5": -100,
    "B6": -118,
}
SCREEN_CONTENT_OFFSET_Y = {
}
# END GENERATED OFFSETS


def slice_x_span(index, width=None, count=None):
    """Pixel x0, x1 of one frame. Fourteen frames split the projection exactly in half."""
    width = COACH_BAND_WIDTH if width is None else int(width)
    count = SLICE_COUNT if count is None else max(1, int(count))
    index = int(index)
    x0 = (index * width) // count
    x1 = ((index + 1) * width) // count
    return x0, max(x0 + 1, x1)


def slice_span_for_ids(slice_ids, order=None, width=None):
    """Inclusive pixel span covering the given screen ids, including an empty frame between them."""
    order = list(DISPLAY_SLICE_ORDER if order is None else order)
    width = COACH_BAND_WIDTH if width is None else int(width)
    count = max(1, len(order))
    indexes = []
    for sid in slice_ids:
        if sid is None:
            continue
        key = sid if sid in order else str(sid)
        if key not in order:
            continue
        indexes.append(order.index(key))
    if not indexes:
        return slice_x_span(0, width, count)
    x0, _x1 = slice_x_span(min(indexes), width, count)
    _x0, x1 = slice_x_span(max(indexes), width, count)
    return x0, x1


def content_width(tile_w) -> int:
    """Pixel width of the calibrator rectangle for one frame."""
    return max(8, int(int(tile_w) * CONTENT_WIDTH_RATIO))


def content_x_box(index, screen_id, width=None, count=None):
    """Left, right, and width of that rectangle after the saved offset.

    Beginning information and test results both use this box so rings, logos,
    and text stay on the same calibrated center.
    """
    width = COACH_BAND_WIDTH if width is None else int(width)
    count = SLICE_COUNT if count is None else max(1, int(count))
    x0, x1 = slice_x_span(index, width, count)
    tile_w = max(1, x1 - x0)
    rect_w = min(content_width(tile_w), tile_w)
    center = (x0 + x1) // 2 + screen_content_offset(screen_id)
    left = center - rect_w // 2
    return left, left + rect_w, rect_w


def content_band_center_x(index, screen_id, width=None, count=None) -> int:
    """Horizontal center of the calibrated content box (same as opening card)."""
    left, _right, rect_w = content_x_box(index, screen_id, width, count)
    return int(left) + int(rect_w) // 2


def content_band_center_y(screen_id, height=None) -> int:
    """Vertical center shared by opening logo, waiting rings, and results rings."""
    height = COACH_BAND_HEIGHT if height is None else int(height)
    return (
        int(CHART_CENTER_Y)
        + int(screen_content_offset_y(screen_id) or 0)
        + int(round(int(height) * float(RESULTS_BAND_DROP)))
    )


def content_band_layout(index, screen_id, width=None, height=None, count=None):
    """left, rect_w, cx, cy — one layout for beginning info and test results."""
    left, _right, rect_w = content_x_box(index, screen_id, width, count)
    cx = int(left) + int(rect_w) // 2
    cy = content_band_center_y(screen_id, height)
    return int(left), int(rect_w), cx, cy


def content_band_mask_span(index, screen_id, width=None, height=None, count=None):
    """Pixel x0, x1 covering both the raw slice and the calibrated content box.

    Large negative offsets (A5 / B5 / …) shift content into the previous frame.
    Processing overlays include screens 3–4 so that overflow stays visible;
    results rings skip 3–4 for the logo — the mask must still cover the shift
    or screen 5 looks cut while Field B processing looked centered.
    """
    width = COACH_BAND_WIDTH if width is None else int(width)
    count = SLICE_COUNT if count is None else max(1, int(count))
    x0, x1 = slice_x_span(index, width, count)
    left, rect_w, _cx, _cy = content_band_layout(index, screen_id, width, height, count)
    return min(int(x0), int(left)), max(int(x1), int(left) + int(rect_w))


_OFFSETS_MTIME = None


def _reload_offsets_if_changed():
    """Pick up a new screen_offset_gui.py save without restarting the player."""
    global SCREEN_CONTENT_OFFSET, SCREEN_CONTENT_OFFSET_Y, _OFFSETS_MTIME
    try:
        mtime = os.path.getmtime(__file__)
    except OSError:
        return
    if _OFFSETS_MTIME == mtime:
        return
    try:
        with open(__file__, encoding="utf-8") as handle:
            text = handle.read()
        start = text.find("# BEGIN GENERATED OFFSETS")
        end = text.find("# END GENERATED OFFSETS")
        block = text[start:end]
        dx_text = block.split("SCREEN_CONTENT_OFFSET = ", 1)[1].split("SCREEN_CONTENT_OFFSET_Y", 1)[0].strip()
        dy_text = block.split("SCREEN_CONTENT_OFFSET_Y = ", 1)[1].strip()
        dx = ast.literal_eval(dx_text)
        dy = ast.literal_eval(dy_text)
        SCREEN_CONTENT_OFFSET = {str(k): int(v) for k, v in dx.items()}
        SCREEN_CONTENT_OFFSET_Y = {str(k): int(v) for k, v in dy.items()}
    except Exception:
        pass
    _OFFSETS_MTIME = mtime


def screen_content_offset(screen_id) -> int:
    """Pixels to shift content left or right. Unknown screens stay centered."""
    _reload_offsets_if_changed()
    try:
        return int(SCREEN_CONTENT_OFFSET.get(str(screen_id), 0))
    except (TypeError, ValueError):
        return 0


def screen_content_offset_y(screen_id) -> int:
    """Pixels to shift content up or down. Unknown screens stay centered."""
    _reload_offsets_if_changed()
    try:
        return int(SCREEN_CONTENT_OFFSET_Y.get(str(screen_id), 0))
    except (TypeError, ValueError):
        return 0


ACTION_PREFERENCE_LABEL = "Action Preference"
FIRST_ACTION_PREFERENCE_LABEL = "First Action Preference"

# Longer tokens first so "aep" is not treated as "ap".
_PREFERENCE_PREFIXES = (
    "first action preference",
    "action preference",
    "fap",
    "fac",
    "aep",
    "ap",
)


def preference_side_line(raw, side="") -> str:
    """Value drawn inside the preference ring: Left, Right, or a dash.

    Older panels stored ``FAP Left`` / ``FAC Right``. The ring label already
    says the full name, so the center line keeps only the side.
    """
    text = str(raw or "").strip()
    low = text.lower()
    for prefix in _PREFERENCE_PREFIXES:
        if (
            low == prefix
            or low.startswith(prefix + " ")
            or low.startswith(prefix + ":")
            or low.startswith(prefix + "-")
        ):
            text = text[len(prefix):].strip(" :-")
            break
    if text in ("", "-"):
        side_text = str(side or "").strip()
        if side_text in ("Left", "Right", "Left / Right"):
            return side_text
        return "-"
    return text


def screen_number(screen_id) -> str:
    """The 1–6 name shown on that field. A3 and B3 both display as 3."""
    text = str(screen_id or "")
    if len(text) >= 2 and text[0] in ("A", "B") and text[1:].isdigit():
        return text[1:]
    return text
