from pathlib import Path
from typing import Any, Dict, List, Optional
import yaml

from app.database import get_connection, log_event

PROFILES_DIR = Path(__file__).resolve().parent


def list_profiles(profiles_dir: Path = PROFILES_DIR) -> List[Dict[str, str]]:
    """Lists all available YAML domain profiles."""
    items: List[Dict[str, str]] = []
    if not profiles_dir.exists():
        return items
    for p in sorted(profiles_dir.glob("*.yaml")):
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            items.append({
                "name": data.get("name", p.stem),
                "display_name": data.get("display_name", p.stem),
                "path": str(p),
            })
        except Exception:
            continue
    return items


def load_profile(name: str = "generic", profiles_dir: Path = PROFILES_DIR) -> Dict[str, Any]:
    """Loads a named YAML profile, falling back to generic.yaml if not found."""
    target = profiles_dir / f"{name}.yaml"
    if not target.exists():
        target = profiles_dir / "generic.yaml"
    if not target.exists():
        return {"name": "generic", "display_name": "Generic", "patterns": {}, "export_schema": {"mode": "schema_driven", "sheets": []}}
    data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    data.setdefault("name", target.stem)
    return data


def get_active_profile_setting() -> str:
    """Returns 'auto' or an explicit profile name stored in app_settings."""
    try:
        conn = get_connection()
        row = conn.execute("SELECT value FROM app_settings WHERE key = 'active_profile'").fetchone()
        conn.close()
        if row and row["value"]:
            return str(row["value"])
    except Exception:
        pass
    return "flyover"


def set_active_profile_setting(profile_name: str, profiles_dir: Path = PROFILES_DIR) -> str:
    """Sets the active profile ('auto' or a valid profile name) in app_settings."""
    if profile_name != "auto":
        target = profiles_dir / f"{profile_name}.yaml"
        if not target.exists():
            raise ValueError(f"Profile '{profile_name}' does not exist")
    conn = get_connection()
    with conn:
        conn.execute("""
            INSERT INTO app_settings (key, value) VALUES ('active_profile', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
        """, (profile_name,))
    conn.close()
    log_event("INFO", "PROFILE", f"Active domain profile set to '{profile_name}'.")
    return profile_name


def auto_select_profile(text: str, filename: str = "", profiles_dir: Path = PROFILES_DIR) -> Dict[str, Any]:
    """
    Scores all YAML profiles in profiles_dir against drawing text + filename,
    returning the highest-scoring profile or falling back to 'generic'.
    """
    combined = f"{filename}\n{text}".upper()
    best_name = "generic"
    best_score = 0

    for p in sorted(profiles_dir.glob("*.yaml")):
        if p.stem == "generic":
            continue
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            kws = [str(k).upper() for k in data.get("match_keywords", [])]
            score = sum(1 for k in kws if k and k in combined)
            if score > best_score:
                best_score = score
                best_name = data.get("name", p.stem)
        except Exception:
            continue

    return load_profile(best_name, profiles_dir=profiles_dir)


def get_active_profile(text_hint: str = "", filename_hint: str = "", profiles_dir: Path = PROFILES_DIR) -> Dict[str, Any]:
    """Returns the active profile (resolving 'auto' via auto_select_profile)."""
    setting = get_active_profile_setting()
    if setting == "auto":
        return auto_select_profile(text_hint, filename_hint, profiles_dir=profiles_dir)
    return load_profile(setting, profiles_dir=profiles_dir)
