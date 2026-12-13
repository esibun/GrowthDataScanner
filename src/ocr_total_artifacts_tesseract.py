import re
import os
import sys
import time
import argparse
import subprocess
import tempfile
from pathlib import Path
from ocr_to_json import parse_relic_data
try:
    import pyautogui
    from PIL import Image, ImageOps
    import numpy as np
    import cv2
    import pytesseract  # Swapped from easyocr
except Exception as e:
    print(f"Missing dependency: {e}")
    print("Install with: pip install pytesseract pyautogui pillow opencv-python numpy pygetwindow")
    sys.exit(1)

# Code to configure Tesseract is removed here; it is expected you have this installed on the system

def preprocess_for_ocr(pil_img):
    """
    Standardizes image to high-contrast Black text on White background.
    """
    # 1. Grayscale
    gray = ImageOps.grayscale(pil_img)
    arr = np.array(gray)
    
    # 2. Upscale (Kept this as it is vital for small game UI numbers)
    arr = cv2.resize(arr, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    
    # 3. Black and White (Otsu's Binarization)
    # This turns light text -> 255 (white) and dark background -> 0 (black)
    _, th = cv2.threshold(arr, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    
    # 4. Invert
    # Flips it: Text becomes 0 (black), Background becomes 255 (white)
    inverted = cv2.bitwise_not(th)
    
    return inverted


def _hyprctl(*args):
    """Run hyprctl and parse its JSON output."""
    proc = subprocess.run(("hyprctl", *args, "-j"), capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"hyprctl {args} failed: {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def find_gfl_window():
    keywords = ("EXILIUM", "GFL2", "GFL")
    try:
        clients = _hyprctl("clients")
        active_ws_id = _hyprctl("activeworkspace")["id"]
    except (FileNotFoundError, RuntimeError, json.JSONDecodeError):
        # Not on Hyprland, or hyprctl unavailable — nothing to match against
        return None

    for c in clients:
        title = (c.get("title") or "").upper()
        if not any(k in title for k in keywords):
            continue

        # hyprctl reports workspace as an object on current versions,
        # a bare int on some older ones — handle both.
        ws = c.get("workspace")
        ws_id = ws.get("id") if isinstance(ws, dict) else ws

        # Only return windows that are actually visible on the active
        # workspace; grim can't capture what isn't being composited.
        if c.get("hidden") or (ws_id is not None and ws_id != active_ws_id):
            continue

        x, y = c["at"]
        w, h = c["size"]
        return SimpleNamespace(title=c.get("title"), left=x, top=y,
                               width=w, height=h)
    return None

def capture_screen(delay: float = 0.0, crop_box=None, save_path: Path = None, window=None, x_start_offset=None):
    if delay > 0:
        time.sleep(delay)

    def _grab_with_grim(geometry: str = None) -> Image.Image:
        """Run `grim` and return the captured region as a PIL Image.

        grim expects geometry in the form "X,Y WxH" using compositor-global
        coordinates. Captures to a temp PNG, which is read back and deleted.
        """
        fd, tmp_path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        cmd = ["grim"]
        if geometry:
            cmd.extend(["-g", geometry])
        cmd.append(tmp_path)
        try:
            try:
                subprocess.run(cmd, check=True, capture_output=True, text=True)
            except subprocess.CalledProcessError as e:
                #grim refuses geometries that don't intersect an output;
                #fall back to a full-screen grab rather than crashing the bot.
                print(f"Warning: grim failed ({e.stderr.strip().strip(chr(10))}). Falling back to full-screen capture.")
                subprocess.run(["grim", tmp_path], check=True)
            img = Image.open(tmp_path)
            img.load()  # force-read pixel data before the temp file is deleted
            return img
        finally:
            if os.path.exists(tmp_path):
                pass
                os.unlink(tmp_path)

    win = window or find_gfl_window()

    if win is not None:
        # win.left / win.top are compositor-global (absolute) coordinates,
        # which is exactly the coordinate space grim's -g flag uses.
        # x_start_offset remains game-window-relative.
        abs_x = win.left + (x_start_offset or 0)
        abs_width = (win.left + win.width) - abs_x

        # Sanity check: Ensure we aren't starting outside the window
        if abs_width <= 0:
            print(f"Warning: x-start offset {x_start_offset} is larger than window width. Using full window.")
            geometry = f"{win.left},{win.top} {win.width}x{win.height}"
        else:
            geometry = f"{abs_x},{win.top} {abs_width}x{win.height}"

        print(f"Capturing Region (grim -g): {geometry}")
        img = _grab_with_grim(geometry=geometry)
    else:
        # Fallback for full screen
        img = _grab_with_grim()
        if x_start_offset is not None and img.width > x_start_offset:
            img = img.crop((x_start_offset, 0, img.width, img.height))

    # Standard PIL crop (Relative to the captured image)
    if crop_box:
        img = img.crop(crop_box)

    if save_path:
        img.save(save_path)

    return img

def ocr_with_tesseract(img_arr):
    # Allow uppercase, lowercase, numbers, and the slash for your artifact count
    # Note: If you only need numbers and the slash, remove the letters to make it even more accurate.
    whitelist = "0123456789/abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXY-Z "
    
    custom_config = f'--oem 3 --psm 6 -c tessedit_char_whitelist={whitelist}'
    
    text = pytesseract.image_to_string(img_arr, config=custom_config)
    return text

def find_total_artifacts(text):
    m = re.search(r'(\d{1,4})\s*/\s*1500', text)
    if m:
        return int(m.group(1))
    if '/1500' in text:
        tokens = re.findall(r'(\d{1,4})', text)
        if tokens:
            return int(tokens[-1])
    return None

def main():
    parser = argparse.ArgumentParser(description="Capture screen and OCR using Tesseract.")
    parser.add_argument("-d", "--delay", type=float, default=0.5, help="Delay before capture")
    parser.add_argument("-e", "--enhance", action="store_true", help="Enable preprocessing")
    parser.add_argument("--crop", type=int, nargs=4, metavar=('L','T','R','B'), help="Optional crop box")
    parser.add_argument("-x", "--x-start", type=int, help="Start capturing from x coordinate")
    args = parser.parse_args()

    crop_box = tuple(args.crop) if args.crop else None
    
    # We pass Path("debug_capture.png") to save the raw crop
    img = capture_screen(
        delay=args.delay, 
        crop_box=crop_box, 
        x_start_offset=args.x_start,
        save_path=Path("debug_capture.png")
    )
    print(f"Raw capture saved to debug_capture.png")

    if args.enhance:
        proc_arr = preprocess_for_ocr(img)
        proc = Image.fromarray(proc_arr)
        # Save the B&W inverted version so you can see what the OCR is reading
        #proc.save("debug_processed.png")
        #print(f"Processed image saved to debug_processed.png")
    else:
        proc = img

    proc.save("debug_final.png")
    print(f"Image saved to debug_final.png")

    # Get text from Tesseract
    text = ocr_with_tesseract(proc)

    # Clean up and print
    print("\n--- OCR RAW OUTPUT ---")
    print(text.strip())
    print("======================")
    print("--- PARSED JSON ---")
    print(parse_relic_data(text.strip()))

if __name__ == "__main__":
    main()
