#!/usr/bin/env python3
import os

# --- CRITICAL FIX: Disable Tokenizer parallelism ---
os.environ["TOKENIZERS_PARALLELISM"] = "false"

import shutil
import sqlite3
import argparse
import json
import sys
import datetime
import stat
import re
import subprocess
from pathlib import Path
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import List, Optional, Dict, Any, Tuple

# --- UI Imports ---
try:
    from rich.console import Console
    from rich.table import Table
    from rich.prompt import Confirm, Prompt
    from rich.panel import Panel
    from rich import box
    console = Console()
except ImportError:
    print("⚠️  Please install rich: pip install rich"); sys.exit(1)

# --- AI Imports ---
try:
    from mlx_lm import load, generate
    MLX_AVAILABLE = True
except ImportError:
    MLX_AVAILABLE = False

# --- Constants ---
CONFIG_FILE = Path.home() / ".smartmover_config.json"
DB_PATH = Path.home() / ".smartmover_state.db"
ZSHRC_PATH = Path.home() / ".zshrc"
AI_MODEL_REPO = "mlx-community/Qwen2.5-1.5B-Instruct-4bit"

# --- 1. Utility Functions ---
def h2b(s):
    if not s or s == "0": return 0
    s = str(s).upper().replace(",", "")
    units = {"K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
    for u in units:
        if s.endswith(u): return int(float(s[:-len(u)]) * units[u])
    if s.endswith("B"): s = s[:-1]
    try: return int(float(s or "0"))
    except: return 0

def format_size(size_bytes):
    for unit in ['B', 'K', 'M', 'G', 'T']:
        if size_bytes < 1024: return f"{size_bytes:.1f}{unit}"
        size_bytes /= 1024
    return f"{size_bytes:.1f}P"

# --- 2. Lock Manager (NEW) ---
class LockManager:
    """Checks if files are currently in use by apps."""
    
    @staticmethod
    def check_lock(path: Path) -> Tuple[bool, str]:
        """Returns (is_locked, app_name)."""
        try:
            # lsof +D returns open files in directory
            # -t terse mode (PIDs only)
            cmd = ["lsof", "+D", str(path)]
            result = subprocess.run(cmd, capture_output=True, text=True)
            
            if result.returncode == 0 and result.stdout.strip():
                # Files are open! Let's find out who.
                # Get the first PID to identify the app
                pid = result.stdout.splitlines()[0].split()[1] # lsof default output col 2 is PID
                
                # Ask ps who owns this PID
                ps_cmd = ["ps", "-p", pid, "-o", "comm="]
                ps_res = subprocess.run(ps_cmd, capture_output=True, text=True)
                app_path = ps_res.stdout.strip()
                app_name = Path(app_path).name if app_path else "Unknown App"
                
                return True, app_name
            return False, ""
        except Exception:
            # If lsof fails, assume safe but warn
            return False, ""

# --- 3. Dashboard ---
class StatusDashboard:
    @staticmethod
    def show(db):
        moved_items = db.get_all_moved()
        zsh_exports = []
        if ZSHRC_PATH.exists():
            with open(ZSHRC_PATH, 'r') as f:
                for line in f:
                    if "export" in line and "SmartMover" in line:
                        match = re.search(r'export ([A-Z_]+)=', line)
                        if match: zsh_exports.append(match.group(1))

        if not moved_items and not zsh_exports: return

        table = Table(title="📊 Current System Status", box=box.SIMPLE)
        table.add_column("Item", style="cyan")
        table.add_column("Type", style="magenta")
        table.add_column("Status", style="green")
        table.add_column("Location", style="dim")

        for name, orig, dest, strat, sz, date in moved_items:
            status = "✅ Active"
            if strat == "symlink":
                if not Path(orig).is_symlink(): 
                    if Path(orig).exists(): status = "🧟 Zombie (Reset Req)"
                    else: status = "❌ Broken Link"
                elif not Path(dest).exists(): status = "⚠️  Dest Missing"
            
            table.add_row(name, strat.upper(), status, str(dest).replace(str(Path.home()), "~"))

        for var in zsh_exports:
            table.add_row(var, "ENV VAR", "✅ Configured", ".zshrc")

        console.print(table); console.print()

# --- 4. AI Engine ---
class MlXRiskAdvisor:
    def __init__(self):
        self.available = MLX_AVAILABLE
        self.model = None; self.tokenizer = None

    def _ensure_model(self):
        if not self.available: return False
        if self.model is None:
            console.print(f"[dim]Loading AI ({AI_MODEL_REPO})...[/dim]")
            self.model, self.tokenizer = load(AI_MODEL_REPO)
        return True

    def assess(self, name, path, size_str, base_risk, base_note) -> Tuple[str, str]:
        if not self._ensure_model(): return base_risk, base_note
        if base_risk == "CRITICAL": return base_risk, base_note

        prompt = f"""Analyze macOS folder safety.
Path: "{path}"
Size: {size_str}
Base Risk: {base_risk}

Rules:
- CRITICAL: Cloud Sync (Drive, Dropbox), System.
- PERF: High I/O (Browsers, Node).
- SAFE: Static Data (AI Models, Archives).

Respond JSON ONLY: {{ "risk": "SAFE"|"PERF"|"CRITICAL", "reason": "Short text" }}"""
        
        messages = [{"role": "user", "content": prompt}]
        prompt_fmt = self.tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        
        try:
            response = generate(self.model, self.tokenizer, prompt=prompt_fmt, max_tokens=100, verbose=False)
            cleaned = response.replace("```json", "").replace("```", "").strip()
            match = re.search(r'\{.*?\}', cleaned, re.DOTALL)
            if match:
                data = json.loads(match.group(0))
                ai_risk = data.get("risk", "UNKNOWN")
                if base_risk == "PERF" and ai_risk == "SAFE": return "PERF", f"{base_note} (AI overruled)"
                return ai_risk, data.get("reason", "AI generated")
        except: pass
        return base_risk, base_note

# --- 5. Risk Manager ---
class RiskManager:
    HARD_RISKS = {
        "Google": ("CRITICAL", "Contains DriveFS/Cloud Sync"),
        "DriveFS": ("CRITICAL", "Google Drive Mount"),
        "Dropbox": ("CRITICAL", "Cloud Sync"),
        "OneDrive": ("CRITICAL", "Cloud Sync"),
        "Firefox": ("PERF", "High I/O Browser Cache"),
        "Chrome": ("PERF", "High I/O Browser Cache"),
        ".npm": ("PERF", "Tiny files (Slow I/O)"),
        "node_modules": ("PERF", "Tiny files (Slow I/O)"),
        "Docker": ("COMPLEX", "Requires Docker restart"),
    }
    @staticmethod
    def assess(name, path, size_str, ai_advisor):
        risk, note = ("UNKNOWN", "Generic Folder")
        if name in RiskManager.HARD_RISKS: risk, note = RiskManager.HARD_RISKS[name]
        elif (path / "DriveFS").exists(): risk, note = ("CRITICAL", "Contains Google Drive")
        elif name.startswith('.'): risk, note = ("SAFE", "Config/Cache folder")
        if ai_advisor and risk != "CRITICAL": risk, note = ai_advisor.assess(name, path, size_str, risk, note)
        return risk, note

# --- 6. Config & ZSH ---
class ZshManager:
    @staticmethod
    def backup_config():
        if ZSHRC_PATH.exists():
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            shutil.copy2(ZSHRC_PATH, ZSHRC_PATH.parent / f".zshrc.backup_{ts}")
    @staticmethod
    def add_export(var, val, mock):
        line = f'export {var}="{val}"'
        if mock: console.print(f"   [dim][MOCK] Append .zshrc: {line}[/dim]"); return
        c = ""
        if ZSHRC_PATH.exists():
            with open(ZSHRC_PATH, 'r') as f: c = f.read()
        if line not in c:
            with open(ZSHRC_PATH, 'a') as f: f.write(f"\n# SmartMover: {var}\n{line}\n")

class ConfigManager:
    DEFAULT_CONFIG = {
        "external_drive_path": "", "min_size_str": "500M",
        "scan_roots": [str(Path.home()/".cache"), str(Path.home()/".npm"), str(Path.home()/".local/share"),
                       str(Path.home()/"miniforge3"), str(Path.home()/"anaconda3"), str(Path.home()/".ollama"),
                       str(Path.home()/".lmstudio"), str(Path.home()/".orbstack"), str(Path.home()/"Library/Application Support"),
                       str(Path.home()/"Documents"), str(Path.home()/"Library/Developer/Xcode/DerivedData")]
    }
    def __init__(self): self.config = self.load_config()
    def load_config(self):
        l = {}
        try: 
            with open(CONFIG_FILE, 'r') as f: l = json.load(f)
        except: pass
        for k, v in self.DEFAULT_CONFIG.items():
            if k not in l: l[k] = v
            if k == "scan_roots": l[k] = list(set(l[k]).union(set(v)))
        return l
    def run_wizard(self):
        while True:
            d = Prompt.ask("Drag External Drive here", default="/Volumes/")
            p = Path(d.strip().replace("'", "").replace('"', ""))
            dest = p / "SmartMover_Data" if p.parent == Path("/Volumes") else p
            if not dest.exists():
                if Confirm.ask(f"Create '{dest}'?"): dest.mkdir(parents=True, exist_ok=True)
                else: continue
            self.config["external_drive_path"] = str(dest); break
        self.save_config()
    def save_config(self): with open(CONFIG_FILE, 'w') as f: json.dump(self.config, f, indent=4)
    def get_external_root(self): 
        if not self.config.get("external_drive_path"): self.run_wizard()
        return Path(self.config["external_drive_path"])
    def get_scan_roots(self): return [Path(p) for p in self.config.get("scan_roots", [])]
    def get_min_bytes(self): return h2b(self.config.get("min_size_str", "500M"))

# --- 7. Database ---
class StateDB:
    def __init__(self, db_path, mock):
        self.mock = mock
        if not mock:
            self.conn = sqlite3.connect(db_path)
            self.conn.execute("CREATE TABLE IF NOT EXISTS moved_items (name TEXT PRIMARY KEY, original_path TEXT, external_path TEXT, strategy TEXT, size_mb REAL, date_moved TEXT)")
            self.conn.commit()
    def log_move(self, name, src, dest, strategy, size_mb):
        if self.mock: return
        self.conn.execute("INSERT OR REPLACE INTO moved_items VALUES (?, ?, ?, ?, ?, datetime('now'))", (name, str(src), str(dest), strategy, size_mb))
        self.conn.commit()
    def is_already_moved(self, path_str):
        if self.mock: return False
        try: return self.conn.execute("SELECT 1 FROM moved_items WHERE original_path=?", (path_str,)).fetchone() is not None
        except: return False
    def get_all_moved(self):
        if self.mock and os.path.exists(DB_PATH):
            try:
                conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
                return conn.execute("SELECT * FROM moved_items").fetchall()
            except: return []
        return self.conn.execute("SELECT * FROM moved_items").fetchall() if not self.mock else []

# --- 8. Strategies (With Repair & Locks) ---
class SymlinkStrategy:
    def _ignore_sockets(self, dir_path, filenames):
        ignored = []
        for name in filenames:
            path = os.path.join(dir_path, name)
            try: 
                if stat.S_ISSOCK(os.stat(path, follow_symlinks=False).st_mode): ignored.append(name)
            except: pass
        return ignored

    def execute(self, src, dest, mock):
        if mock: return True
        
        # 1. CHECK LOCKS
        is_locked, app_name = LockManager.check_lock(src)
        if is_locked:
            console.print(f"\n[bold red]🛑 STOP: {app_name} is using files in this folder![/bold red]")
            console.print(f"   Please Quit {app_name} (Cmd+Q) and try again.")
            return False

        # 2. CHECK ZOMBIE STATE (Repair)
        if dest.exists():
            console.print(f"\n[bold yellow]🧟 Zombie State Detected![/bold yellow]")
            console.print(f"   Destination '{dest.name}' already exists on external drive.")
            console.print(f"   This happens when a previous move failed midway.")
            if Confirm.ask(f"   [bold white on red] REPAIR? [/] Delete external copy and retry fresh?"):
                try:
                    shutil.rmtree(dest)
                    console.print("   [green]✔ External copy cleaned. Retrying move...[/green]")
                except Exception as e:
                    console.print(f"   [red]Repair failed: {e}[/red]"); return False
            else:
                console.print("   Skipped."); return False

        try:
            shutil.copytree(src, dest, symlinks=True, ignore=self._ignore_sockets)
            shutil.rmtree(src)
            os.symlink(dest, src)
            return True
        except Exception as e:
            console.print(f"[bold red]Error:[/bold red] {e}")
            # Rollback: If we copied but failed to delete source, kill dest so we don't have duplicates
            if dest.exists() and src.exists():
                console.print("[yellow]↺ Rolling back: Deleting incomplete external copy...[/yellow]")
                shutil.rmtree(dest, ignore_errors=True)
            return False

class EnvVarStrategy:
    def __init__(self, var): self.var = var
    def execute(self, src, dest, mock):
        if mock: ZshManager.add_export(self.var, dest, mock=True); return True
        
        # Env Vars usually safe to move even if locked, but check anyway
        is_locked, app = LockManager.check_lock(src)
        if is_locked:
             console.print(f"[yellow]⚠️  Warning: {app} is using this folder. Proceeding might crash it.[/yellow]")
             if not Confirm.ask("Proceed anyway?"): return False

        if dest.exists():
            console.print("[yellow]Skipping: Dest exists.[/yellow]"); return False
        try:
            shutil.move(str(src), str(dest))
            ZshManager.add_export(self.var, dest, mock=False); return True
        except Exception as e: console.print(f"[red]Error: {e}[/red]"); return False

# --- 9. Scanner ---
@dataclass
class ScanResult:
    path: Path
    size_bytes: int
    strategy: str
    env_var: Optional[str]
    risk_level: str
    risk_note: str

class StorageScanner:
    KNOWN = {
        "huggingface": ("env", "HF_HOME"), "puppeteer": ("env", "PUPPETEER_CACHE_DIR"),
        "uv": ("env", "UV_CACHE_DIR"), "pip": ("env", "PIP_CACHE_DIR"),
        "torch": ("env", "TORCH_HOME"), "data": ("symlink", None),
        ".orbstack": ("symlink", None), ".colima": ("symlink", None),
        "anaconda3": ("symlink", None), "miniforge3": ("symlink", None),
        ".ollama": ("symlink", None), ".lmstudio": ("symlink", None),
        ".npm": ("symlink", None), "DerivedData": ("symlink", None),
        "Code": ("symlink", None), "Docker": ("symlink", None), "Windsurf": ("symlink", None),
    }
    def get_size(self, p):
        import subprocess
        try: return int(subprocess.check_output(['du', '-sk', str(p)], stderr=subprocess.DEVNULL).split()[0]) * 1024
        except: return 0

    def scan(self, roots, db, min_b, adv):
        res = []; scanned = set()
        with console.status("[bold green]Scanning...[/bold green]"):
            for r in roots:
                if not r.exists(): continue
                # Direct Check
                if r.name in self.KNOWN:
                    if db.is_already_moved(str(r)): continue
                    sz = self.get_size(r)
                    if sz > min_b:
                        rk, nt = RiskManager.assess(r.name, r, format_size(sz), adv)
                        res.append(ScanResult(r, sz, self.KNOWN[r.name][0], self.KNOWN[r.name][1], rk, nt))
                    continue
                # Subdirs
                try:
                    for i in r.iterdir():
                        if str(i) in scanned or db.is_already_moved(str(i)): continue
                        scanned.add(str(i))
                        if i.is_dir():
                            if i.name.startswith('.') and i.name not in self.KNOWN: continue
                            sz = self.get_size(i)
                            if sz < min_b: continue
                            rk, nt = RiskManager.assess(i.name, i, format_size(sz), adv)
                            if i.name in self.KNOWN:
                                res.append(ScanResult(i, sz, self.KNOWN[i.name][0], self.KNOWN[i.name][1], rk, nt))
                            else:
                                res.append(ScanResult(i, sz, "symlink", None, rk, nt))
                except: continue
        return sorted(res, key=lambda x: x.size_bytes, reverse=True)

# --- 10. Main ---
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true", help="Real Run")
    parser.add_argument("--reset", action="store_true", help="Reset Config")
    parser.add_argument("--ai", action="store_true", help="AI Risk Eval")
    args = parser.parse_args()

    cm = ConfigManager()
    if args.reset or not cm.get_external_root().exists(): cm.run_wizard()
    ext = cm.get_external_root()
    adv = MlXRiskAdvisor() if args.ai else None
    is_mock = not args.execute

    if is_mock: console.rule("[bold blue]🛡️  MOCK MODE[/bold blue]")
    else: console.rule("[bold red]⚠️  EXECUTE MODE[/bold red]"); ZshManager.backup_config()

    db = StateDB(DB_PATH, mock=is_mock)
    StatusDashboard.show(db)
    
    cands = StorageScanner().scan(cm.get_scan_roots(), db, cm.get_min_bytes(), adv)
    if not cands: console.print("\n[green]✅ Clean.[/green]"); return

    t = Table(title=f"Found {len(cands)} Candidates")
    t.add_column("Name", style="cyan"); t.add_column("Size", style="magenta", justify="right")
    t.add_column("Risk", justify="center"); t.add_column("Note", style="dim")
    for c in cands:
        bdg = "[red]CRIT[/]" if c.risk_level=="CRITICAL" else "[yellow]PERF[/]" if c.risk_level=="PERF" else "[green]SAFE[/]" if c.risk_level=="SAFE" else "[blue]?[/]"
        t.add_row(c.path.name, format_size(c.size_bytes), bdg, c.risk_note)
    console.print(t); console.print()

    if is_mock: console.print("[dim]Run --execute to move.[/dim]")
    else:
        console.print("[bold]Interactive Mode: 'y' to move, 'n' to skip.[/bold]\n")
        for c in cands:
            if c.risk_level == "CRITICAL":
                console.print(f"\n[bold red]⚠️  CRITICAL: {c.path.name}[/bold red]")
                if not Confirm.ask(f"    Force move?"): continue
            elif c.risk_level == "PERF":
                console.print(f"\n[yellow]⚠️  Perf Hit: {c.path.name}[/yellow]")
                if not Confirm.ask(f"    Move anyway?"): continue
            else:
                if not Confirm.ask(f"Move [cyan]{c.path.name}[/cyan] ({format_size(c.size_bytes)})?"): continue

            console.print(f"Processing [bold]{c.path.name}[/bold]...")
            s = EnvVarStrategy(c.env_var) if c.strategy == "env" else SymlinkStrategy()
            if s.execute(c.path, ext / c.path.name, False):
                db.log_move(c.path.name, c.path, ext / c.path.name, c.strategy, c.size_bytes)

        console.print(Panel("[bold green]Done![/bold green]\nRun: source ~/.zshrc"))

if __name__ == "__main__": main()
