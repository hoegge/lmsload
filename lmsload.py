#!/usr/bin/env python3
"""
LM Studio Model Loader (lmsload)

A terminal UI to browse, load, and unload models from a local LM Studio server.

Controls:
  Up/Down / k/j   Scroll model list
  PgUp/PgDn       Page through the model list
  Enter           Load the selected model (ignored if already loaded)
  Double-click    Load / unload the clicked model (single click selects)
  Scroll wheel    Move selection up/down
  /               Live search models
  s               Toggle sort (name/size)
  r               Refresh model list from server
  o               Server options (switch/add/delete servers)
  u               Unload the selected model
  q / Esc         Quit

Server settings stored in ~/.config/lmsload/config.yaml
"""

import argparse
import curses
import os
import queue
import threading
import time
import urllib.request
import urllib.error
import json
import yaml

from pathlib import Path
from urllib.parse import urlparse


DEFAULT_HOST = "http://localhost:1234"
LIST_TOP = 3  # first model row: below header, loaded-status, and list-label rows
CONFIG_DIR = Path.home() / ".config" / "lmsload"
CONFIG_FILE = CONFIG_DIR / "config.yaml"
LEGACY_CONFIG_FILE = Path.home() / ".config" / "lmsmc" / "config.yaml"  # pre-rename location


def _http_error_detail(exc):
    """Best-effort error description from an HTTPError response body."""
    try:
        body = json.loads(exc.read().decode())
    except Exception:
        return exc.reason or ""
    if isinstance(body, dict) and "error" in body:
        return str(body["error"])
    return str(body)


def api_get(base_url, path, timeout=5):
    """GET request to the LM Studio API."""
    url = f"{base_url}{path}"
    req = urllib.request.Request(url)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise ConnectionError(f"HTTP {e.code}: {_http_error_detail(e)}")
    except urllib.error.URLError as e:
        raise ConnectionError(f"Cannot reach {url}: {e.reason}")


def api_post(base_url, path, body=None, timeout=30):
    """POST request to the LM Studio API."""
    url = f"{base_url}{path}"
    data = json.dumps(body).encode() if body else b""
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise ConnectionError(f"HTTP {e.code}: {_http_error_detail(e)}")
    except urllib.error.URLError as e:
        raise ConnectionError(f"Cannot reach {url}: {e.reason}")


SORT_MODES = [
    ("unsorted", None),
    ("name", lambda m: format_model_name(m).casefold()),
    ("size", lambda m: m.get("size_bytes") or 0),
]

DEFAULT_SORT_INDEX = 0


def normalize_server_url(host):
    """Add the default HTTP scheme and remove a trailing slash."""
    host = host.strip()
    if "://" not in host:
        host = f"http://{host}"
    return host.rstrip("/")


def fetch_models(base_url):
    """Return (model_list, loaded_instance_ids) from the v1 API."""
    data = api_get(base_url, "/api/v1/models")
    models = data.get("models", [])
    loaded_ids = set()
    for m in models:
        for inst in m.get("loaded_instances", []):
            loaded_ids.add(inst.get("id"))
    return models, loaded_ids


def load_model(base_url, model_id):
    """Load a model by ID."""
    return api_post(base_url, "/api/v1/models/load", {"model": model_id})


def unload_model(base_url, instance_id):
    """Unload a model by instance ID."""
    return api_post(base_url, "/api/v1/models/unload", {"instance_id": instance_id})


def format_model_name(model):
    """Extract a readable name from a model dict (v1 API)."""
    display = model.get("display_name") or model.get("key", "unknown")
    key = model.get("key")
    if key and key != display:
        return f"{display} ({key})"
    return display


def is_model_loaded(model, instance_ids):
    """Check if a model has any loaded instances."""
    for inst in model.get("loaded_instances", []):
        if inst.get("id") in instance_ids:
            return True
    return False


def format_capabilities(model):
    """Extract and format capability labels (vision, tool_use)."""
    caps = model.get("capabilities", {}) or {}
    vision = caps.get("vision", False)
    tools = caps.get("trained_for_tool_use", False)
    parts = []
    if vision:
        parts.append(("Vision", 7))   # pair 7 = yellow for vision
    if tools:
        parts.append(("Tools", 8))    # pair 8 = magenta for tools
    return parts


def format_loaded_status(instance_ids, models):
    """Format loaded model status line showing all loaded instances."""
    if not instance_ids:
        return "No model loaded"
    names = []
    for inst_id in sorted(instance_ids):
        for m in models:
            for inst in m.get("loaded_instances", []):
                if inst.get("id") == inst_id:
                    names.append(m.get("display_name") or m.get("key", "unknown"))
                    break
    return f"Loaded: {', '.join(names)}"


def format_size(model):

    """Format model size in GB with one decimal place."""
    size_bytes = model.get("size_bytes")
    if not size_bytes:
        return ""
    gb = size_bytes / (1024 ** 3)
    return f"[{gb:.1f}GB]"


def load_config():
    """Load server list from config file, falling back to the old lmsmc location."""
    for path in (CONFIG_FILE, LEGACY_CONFIG_FILE):
        if path.exists():
            with open(path) as f:
                return yaml.safe_load(f) or {}
    return {"servers": [DEFAULT_HOST], "current_index": 0}


def save_config(cfg):
    """Save server list to config file."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_FILE, "w") as f:
        yaml.dump(cfg, f, default_flow_style=False)


def get_current_server(cfg):
    """Return the currently selected server URL."""
    idx = cfg.get("current_index", 0)
    servers = cfg.get("servers", [DEFAULT_HOST])
    if not servers:
        return DEFAULT_HOST
    return servers[min(idx, len(servers) - 1)]


def server_options_screen(stdscr, cfg):
    """Show server options screen: list servers, select, add new."""
    servers = cfg.get("servers", [DEFAULT_HOST])
    current_idx = cfg.get("current_index", 0)
    selected = current_idx
    status_msg = ""

    def draw():
        stdscr.erase()
        h, w = stdscr.getmaxyx()

        header = " Server Options "
        stdscr.attron(curses.color_pair(1) | curses.A_BOLD)
        stdscr.addnstr(0, 0, header.center(w), w - 1)
        stdscr.attroff(curses.color_pair(1) | curses.A_BOLD)

        help_line = "[Up/Down] Select  [Enter] Use server  [a] Add  [d] Delete  [q] Back"
        stdscr.attron(curses.color_pair(1))
        stdscr.addnstr(h - 1, 0, help_line.center(w), w - 1)
        stdscr.attroff(curses.color_pair(1))

        if status_msg:
            stdscr.attron(curses.color_pair(4))
            stdscr.addnstr(h - 2, 0, f" {status_msg}", w - 1)
            stdscr.attroff(curses.color_pair(4))

        list_start = 2
        list_height = h - list_start - 2
        if status_msg:
            list_height -= 1

        if list_height > 0:
            stdscr.addnstr(list_start - 1, 0, f" Servers ({len(servers)}):", w - 1)
            for i in range(list_height):
                if i >= len(servers):
                    break
                row = list_start + i
                prefix = ">" if i == selected else " "
                marker = " *" if i == current_idx else ""
                line = f"{prefix} {servers[i]}{marker}"
                if i == selected:
                    stdscr.attron(curses.color_pair(5) | curses.A_BOLD)
                stdscr.addnstr(row, 1, line[:w - 3], w - 3)
                if i == selected:
                    stdscr.attroff(curses.color_pair(5) | curses.A_BOLD)

        stdscr.refresh()

    def add_server():
        nonlocal status_msg
        stdscr.erase()
        h, w = stdscr.getmaxyx()

        header = " Add Server "
        stdscr.attron(curses.color_pair(1) | curses.A_BOLD)
        stdscr.addnstr(0, 0, header.center(w), w - 1)
        stdscr.attroff(curses.color_pair(1) | curses.A_BOLD)

        prompt = " Address (e.g. 192.168.1.1): "
        stdscr.addnstr(2, 1, prompt, w - 3)

        port_prompt = " Port (default 1234): "
        stdscr.addnstr(3, 1, port_prompt, w - 3)

        help_line = "[Enter] Confirm  [Esc] Cancel"
        stdscr.attron(curses.color_pair(1))
        stdscr.addnstr(h - 1, 0, help_line.center(w), w - 1)
        stdscr.attroff(curses.color_pair(1))

        stdscr.refresh()

        address = ""
        port = ""
        field = 0  # 0=address, 1=port

        stdscr.nodelay(False)

        while True:
            # Redraw input fields
            row = 2 if field == 0 else 3
            col = len(prompt) if field == 0 else len(port_prompt)
            current_text = address if field == 0 else port
            stdscr.addnstr(row, col, current_text, w - col - 1)
            stdscr.move(row, col + len(current_text))
            stdscr.refresh()

            ch = stdscr.getch()

            if ch == 27:
                return
            elif ch in (10, 13):
                if field == 0:
                    field = 1
                else:
                    addr = address.strip()
                    prt = port.strip() or "1234"
                    if not addr:
                        status_msg = "Address required"
                        return
                    if not prt.isdigit():
                        status_msg = "Port must be a number"
                        return
                    url = normalize_server_url(addr)
                    try:
                        has_port = urlparse(url).port is not None
                    except ValueError:
                        status_msg = "Invalid address"
                        return
                    if not has_port:
                        url = f"{url}:{prt}"
                    if url not in servers:
                        servers.append(url)
                        cfg["current_index"] = len(servers) - 1
                        status_msg = f"Added {url}"
                    else:
                        status_msg = "Server already in list"
                    return
            elif ch in (9, curses.KEY_DOWN):
                if field == 0:
                    field = 1
            elif ch == curses.KEY_UP:
                field = 0
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                if field == 0:
                    address = address[:-1]
                else:
                    port = port[:-1]
            elif 32 <= ch < 127:
                if field == 0:
                    address += chr(ch)
                else:
                    port += chr(ch)

    draw()

    while True:
        stdscr.timeout(200)
        ch = stdscr.getch()

        if ch == ord("q") or ch == 27:
            cfg["current_index"] = current_idx
            save_config(cfg)
            return
        elif ch == ord("a"):
            add_server()
            draw()
        elif ch == ord("d"):
            if len(servers) > 1 and selected < len(servers):
                removed = servers.pop(selected)
                if selected >= len(servers):
                    selected = len(servers) - 1
                if current_idx >= len(servers):
                    current_idx = len(servers) - 1
                elif current_idx > selected:
                    current_idx -= 1
                cfg["current_index"] = current_idx
                status_msg = f"Removed {removed}"
            elif len(servers) <= 1:
                status_msg = "Cannot remove last server"
            draw()
        elif ch == curses.KEY_UP:
            if servers:
                selected = max(0, selected - 1)
                draw()
        elif ch == curses.KEY_DOWN:
            if servers:
                selected = min(len(servers) - 1, selected + 1)
                draw()
        elif ch in (10, 13):
            if servers and selected < len(servers):
                current_idx = selected
                cfg["current_index"] = current_idx
                save_config(cfg)
                return


def main(stdscr, host):
    curses.curs_set(0)
    stdscr.nodelay(False)
    stdscr.keypad(True)
    try:
        # Arrow keys arrive as multi-byte escape sequences. A very short delay
        # intermittently splits them, especially through tmux or SSH.
        curses.set_escdelay(250)
    except AttributeError:  # Python < 3.9
        pass

    help_line = "[/] Search [s] Sort [r] Refresh [o] Servers [Enter] Load [u] Unload [q] Quit"

    models = []
    selected = 0
    scroll_offset = 0
    search_mode = False
    search_query = ""
    sort_mode_index = DEFAULT_SORT_INDEX
    status_msg = ""
    status_time = 0
    loaded_instance_ids = set()
    loading = False

    # Load server config
    cfg = load_config()
    current_host = get_current_server(cfg)
    if host is None:
        host = current_host
    else:
        host = normalize_server_url(host)

    def get_filtered():
        """Return filtered/sorted model list."""
        filtered = list(models)
        if search_query:
            q = search_query.casefold()
            filtered = [m for m in filtered if q in format_model_name(m).casefold() or q in m.get("key", "").casefold()]
        _, sort_key = SORT_MODES[sort_mode_index]
        if len(filtered) > 1 and sort_key is not None:
            filtered.sort(key=sort_key, reverse=sort_mode_index == 2)
        return filtered

    def refresh_state():
        nonlocal models, loaded_instance_ids, status_msg, status_time
        try:
            models, loaded_instance_ids = fetch_models(host)
        except Exception as e:
            status_msg = f"Error: {e}"
            status_time = time.time()

    def draw(filtered):
        nonlocal scroll_offset
        stdscr.erase()
        h, w = stdscr.getmaxyx()

        # Header
        stdscr.attron(curses.color_pair(1) | curses.A_BOLD)
        stdscr.addnstr(0, 0, f" Server: {host} ", w - 1)
        stdscr.attroff(curses.color_pair(1) | curses.A_BOLD)

        # Loaded model status
        stdscr.attron(curses.color_pair(2))
        stdscr.addnstr(1, 0, f" {format_loaded_status(loaded_instance_ids, models)}", w - 1)
        stdscr.attroff(curses.color_pair(2))

        # Loading indicator
        if loading:
            stdscr.attron(curses.color_pair(3) | curses.A_BOLD)
            stdscr.addnstr(LIST_TOP - 1, 0, " Loading... please wait. ", w - 1)
            stdscr.attroff(curses.color_pair(3) | curses.A_BOLD)

        # Model list
        list_start = LIST_TOP
        list_height = h - list_start - 2

        if list_height > 0 and not loading:
            sort_name_fn, _ = SORT_MODES[sort_mode_index]
            label = f" Models ({len(filtered)}): [{sort_name_fn}]"
            if search_mode:
                label += f" [/{search_query}]"
            stdscr.addnstr(list_start - 1, 0, label, w - 1)

            if filtered:
                # Keep the selected row inside the visible window
                if selected < scroll_offset:
                    scroll_offset = selected
                elif selected >= scroll_offset + list_height:
                    scroll_offset = selected - list_height + 1
                scroll_offset = max(0, min(scroll_offset, len(filtered) - 1))

                for i in range(list_height):
                    row = list_start + i
                    idx = scroll_offset + i
                    if row >= h - 1 or idx >= len(filtered):
                        break
                    m = filtered[idx]
                    name = format_model_name(m)
                    size = format_size(m)
                    is_loaded = is_model_loaded(m, loaded_instance_ids)
                    prefix = ">" if idx == selected else ("*" if is_loaded else " ")
                    line = f"{prefix} {name}  {size}"

                    if idx == selected:
                        selected_pair = 9 if is_loaded else 5
                        selected_attr = curses.color_pair(selected_pair)
                        if not is_loaded:
                            selected_attr |= curses.A_BOLD
                        stdscr.attron(selected_attr)
                    elif is_loaded:
                        stdscr.attron(curses.color_pair(6) | curses.A_BOLD)
                    stdscr.addnstr(row, 1, line, w - 3)
                    if idx == selected:
                        stdscr.attroff(selected_attr)
                    elif is_loaded:
                        stdscr.attroff(curses.color_pair(6) | curses.A_BOLD)

                    # Capability badges
                    caps = format_capabilities(m)
                    col = len(line) + 1
                    for cap_label, cp in caps:
                        if col < w - 2:
                            stdscr.attron(curses.color_pair(cp) | curses.A_BOLD)
                            stdscr.addnstr(row, col, f" {cap_label}", w - col)
                            stdscr.attroff(curses.color_pair(cp) | curses.A_BOLD)
                        col += len(cap_label) + 2
            else:
                hint = ""
                if not models:
                    hint = "No models found on server"
                elif search_query:
                    hint = "No models match your search"
                if hint and not (status_msg and time.time() - status_time < 3):
                    stdscr.addnstr(list_start, 1, hint, w - 3)

        # Status / help line
        if status_msg and (time.time() - status_time < 3):
            stdscr.attron(curses.color_pair(4))
            stdscr.addnstr(h - 1, 0, f" {status_msg}", w - 1)
            stdscr.attroff(curses.color_pair(4))
        elif search_mode:
            prompt = f" /{search_query} "
            stdscr.attron(curses.color_pair(1) | curses.A_BOLD)
            stdscr.addnstr(h - 1, 0, prompt.center(w), w - 1)
            stdscr.attroff(curses.color_pair(1) | curses.A_BOLD)
        else:
            stdscr.attron(curses.color_pair(1))
            stdscr.addnstr(h - 1, 0, help_line.center(w), w - 1)
            stdscr.attroff(curses.color_pair(1))

        stdscr.refresh()

    def do_load(target):
        """Load a model in the background so the UI stays responsive."""
        nonlocal loading, status_msg, status_time
        model_key = target.get("key", target.get("id", "unknown"))
        model_name = format_model_name(target)
        if target.get("loaded_instances"):
            # A second load would spawn another instance (key:2) needing its own unload
            status_msg = f"{model_name} is already loaded"
            status_time = time.time()
            return
        loading = True
        status_msg = f"Loading {model_name}..."
        status_time = time.time()
        target_host = host

        def worker():
            try:
                load_model(target_host, model_key)
                action_results.put(f"Loaded {model_name}")
            except Exception as e:
                action_results.put(f"Load failed: {e}")

        threading.Thread(target=worker, daemon=True).start()

    def do_unload(target):
        """Unload the first loaded instance of a model in the background."""
        nonlocal loading, status_msg, status_time
        instances = target.get("loaded_instances", [])
        if not instances:
            status_msg = "Selected model is not loaded"
            status_time = time.time()
            return
        model_name = format_model_name(target)
        instance_id = instances[0].get("id")
        if len(instances) > 1:
            done_msg = f"Unloaded one of {len(instances)} loaded instances of {model_name}"
        else:
            done_msg = f"Unloaded {model_name}"
        loading = True
        status_msg = f"Unloading {model_name}..."
        status_time = time.time()
        target_host = host

        def worker():
            try:
                unload_model(target_host, instance_id)
                action_results.put(done_msg)
            except Exception as e:
                action_results.put(f"Unload failed: {e}")

        threading.Thread(target=worker, daemon=True).start()

    # Initialize colors
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_CYAN, -1)
    curses.init_pair(2, curses.COLOR_GREEN, -1)
    curses.init_pair(3, curses.COLOR_YELLOW, -1)
    curses.init_pair(4, curses.COLOR_MAGENTA, -1)
    curses.init_pair(5, curses.COLOR_BLACK, curses.COLOR_WHITE)
    curses.init_pair(6, curses.COLOR_GREEN, -1)
    curses.init_pair(7, curses.COLOR_YELLOW, -1)
    curses.init_pair(8, curses.COLOR_MAGENTA, -1)
    curses.init_pair(9, curses.COLOR_BLACK, curses.COLOR_GREEN)

    curses.mousemask(curses.BUTTON1_CLICKED | curses.BUTTON1_DOUBLE_CLICKED |
                     curses.BUTTON4_CLICKED | curses.BUTTON5_CLICKED)
    curses.mouseinterval(400)  # max ms between clicks of a double-click

    refresh_state()
    last_refresh = time.time()
    refresh_results = queue.Queue()
    action_results = queue.Queue()
    refresh_in_progress = False
    data_version = 0

    def start_background_refresh():
        """Fetch server state without blocking keyboard input."""
        nonlocal refresh_in_progress
        if refresh_in_progress or loading:
            return

        refresh_host = host
        version = data_version
        refresh_in_progress = True

        def worker():
            try:
                result = fetch_models(refresh_host)
                refresh_results.put((refresh_host, result, None, version))
            except Exception as e:
                refresh_results.put((refresh_host, None, e, version))

        threading.Thread(target=worker, daemon=True).start()

    def apply_background_refresh():
        """Apply completed refreshes on the curses thread."""
        nonlocal models, loaded_instance_ids, status_msg, status_time
        nonlocal refresh_in_progress
        try:
            refresh_host, result, error, version = refresh_results.get_nowait()
        except queue.Empty:
            return

        refresh_in_progress = False
        if refresh_host != host or version != data_version:
            return
        if error is not None:
            status_msg = f"Error: {error}"
            status_time = time.time()
        else:
            models, loaded_instance_ids = result

    def apply_action_result():
        """Apply a completed load/unload result on the curses thread."""
        nonlocal loading, status_msg, status_time, last_refresh, data_version
        try:
            message = action_results.get_nowait()
        except queue.Empty:
            return
        loading = False
        status_msg = message
        status_time = time.time()
        data_version += 1
        last_refresh = 0

    while True:
        apply_action_result()
        apply_background_refresh()
        if not loading and time.time() - last_refresh > 5 and not refresh_in_progress:
            start_background_refresh()
            last_refresh = time.time()

        filtered = get_filtered()
        if filtered:
            selected = max(0, min(selected, len(filtered) - 1))

        draw(filtered)

        stdscr.timeout(500)
        ch = stdscr.getch()

        if ch == -1:
            continue

        if ch == curses.KEY_MOUSE:
            try:
                _, mx, my, _, bstate = curses.getmouse()
            except curses.error:
                continue
            if bstate & (curses.BUTTON4_CLICKED | curses.BUTTON5_CLICKED):
                step = -1 if bstate & curses.BUTTON4_CLICKED else 1
                if filtered:
                    selected = max(0, min(len(filtered) - 1, selected + step))
                continue
            h, _ = stdscr.getmaxyx()
            i = my - LIST_TOP
            if 0 <= i < h - LIST_TOP - 2:
                idx = scroll_offset + i
                if idx < len(filtered):
                    selected = idx
                    if bstate & curses.BUTTON1_DOUBLE_CLICKED and not loading:
                        target = filtered[idx]
                        if target.get("loaded_instances"):
                            do_unload(target)
                        else:
                            do_load(target)
            continue

        if search_mode:
            if ch in (10, 13):
                if filtered and not loading:
                    target = filtered[selected]
                    search_mode = False
                    search_query = ""
                    selected = 0
                    do_load(target)
            elif ch == 27:
                search_mode = False
                search_query = ""
                selected = 0
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                search_query = search_query[:-1]
                selected = 0
            elif ch == curses.KEY_UP or ch == ord("k"):
                selected = max(0, selected - 1)
            elif ch == curses.KEY_DOWN or ch == ord("j"):
                selected = min(len(filtered) - 1, selected + 1)
            elif ch in (curses.KEY_NPAGE, curses.KEY_PPAGE):
                if filtered:
                    page = max(1, stdscr.getmaxyx()[0] - LIST_TOP - 3)
                    step = page if ch == curses.KEY_NPAGE else -page
                    selected = max(0, min(len(filtered) - 1, selected + step))
            elif 32 <= ch < 127:
                search_query += chr(ch)
                selected = 0

        elif ch == ord("q") or ch == 27:
            break
        elif ch == curses.KEY_UP or ch == ord("k"):
            selected = max(0, selected - 1)
        elif ch == curses.KEY_DOWN or ch == ord("j"):
            selected = min(len(filtered) - 1, selected + 1)
        elif ch in (curses.KEY_NPAGE, curses.KEY_PPAGE):
            if filtered:
                page = max(1, stdscr.getmaxyx()[0] - LIST_TOP - 3)
                step = page if ch == curses.KEY_NPAGE else -page
                selected = max(0, min(len(filtered) - 1, selected + step))
        elif ch == ord("/"):
            search_mode = True
            search_query = ""
        elif ch == ord("s"):
            sort_mode_index = (sort_mode_index + 1) % len(SORT_MODES)
            name_fn, _ = SORT_MODES[sort_mode_index]
            direction = "largest first" if name_fn == "size" else ""
            status_msg = f"Sort: {name_fn} ({direction})" if direction else f"Sort: {name_fn}"
            status_time = time.time()
        elif ch == ord("r"):
            last_refresh = 0
        elif ch == ord("o"):
            server_options_screen(stdscr, cfg)
            new_host = get_current_server(cfg)
            if new_host != host:
                host = new_host
                selected = 0
                models = []
                loaded_instance_ids = set()
                refresh_state()
        elif ch in (10, 13):
            if filtered and not loading:
                do_load(filtered[selected])
        elif ch == ord("u"):
            if not loading and filtered:
                do_unload(filtered[selected])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="lmsload - LM Studio Model Loader",
        add_help=False,
    )
    parser.add_argument(
        "--help",
        action="help",
        help="Show this help message and exit",
    )
    parser.add_argument(
        "-h",
        "--host",
        default=None,
        metavar="HOST",
        help="LM Studio server address (default: configured server)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Print API responses to stdout before launching TUI",
    )
    args = parser.parse_args()

    if args.debug:
        try:
            debug_host = normalize_server_url(args.host) if args.host else get_current_server(load_config())
            models, loaded_id = fetch_models(debug_host)
            print(f"Models API returned {len(models)} models:")
            for m in models:
                print(f"  {m}")
            print(f"Loaded model: {loaded_id!r}")
        except Exception as e:
            print(f"Debug error: {e}")

    curses.wrapper(main, args.host)
