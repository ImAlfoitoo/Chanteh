"""Verification tests for Phase 1 deliverables:
1. Official Telegram skill, Agent Vision ("eyes") skill, YouTube/Browser Research skill (strictly inside Chanteh)
2. Local Vision Probe (image stats + FFmpeg 2x2 video contact sheet + strict Chanteh root containment)
3. YouTube URL/ID extractor
4. Real stdio MCP ClientSession handshake + live tool execution for both local MCP servers
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from core.config import BASE_DIR as ROOT, tool


def test_phase1_skills_and_mcp_configs_contained_inside_chanteh():
    for skill_name in ("telegram-bot-skill", "agent-vision-eyes", "youtube-browser-research"):
        ag_skill = ROOT / ".agent" / "skills" / skill_name / "SKILL.md"
        cl_skill = ROOT / ".claude" / "skills" / skill_name / "SKILL.md"
        assert ag_skill.is_file(), f"Missing {ag_skill}"
        assert cl_skill.is_file(), f"Missing {cl_skill}"
        text = ag_skill.read_text(encoding="utf-8")
        assert text.startswith("---\n") and f"name: {skill_name}" in text

    tg_ref = ROOT / ".agent" / "skills" / "telegram-bot-skill" / "references" / "official-bot-api-10.5.md"
    assert tg_ref.is_file() and "Bot API 10.5" in tg_ref.read_text(encoding="utf-8")

    # Plugin MCP config + project .mcp.json both point strictly inside ROOT
    for cfg_path in (
        ROOT / ".agent" / "plugins" / "chanteh-mcp-kit" / "mcp_config.json",
        ROOT / ".mcp.json",
    ):
        assert cfg_path.is_file()
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        servers = cfg["mcpServers"]
        assert {"chanteh-workspace", "chanteh-research", "chanteh-vision"} <= set(servers)
        for srv in servers.values():
            assert str(ROOT).lower() in srv["command"].lower()
            assert any(str(ROOT).lower() in a.lower() for a in srv["args"])

    assert (ROOT / ".agent" / "plugins" / "chanteh-mcp-kit" / "plugin.json").is_file()
    assert (ROOT / "docs" / "PHASE1_RESEARCH_CATALOG.md").is_file()


def test_vision_probe_image_video_and_containment(tmp_path: Path):
    sys.path.insert(0, str(ROOT / ".agent" / "skills" / "agent-vision-eyes" / "scripts"))
    import vision_probe

    # Real image inspection
    img_path = tmp_path / "sample.png"
    im = Image.new("RGB", (320, 180), (40, 110, 200))
    ImageDraw.Draw(im).rectangle((20, 20, 300, 160), outline=(255, 255, 255), width=6)
    im.save(img_path)
    info = vision_probe.inspect_image(img_path, run_ocr=False)
    assert info["width"] == 320 and info["height"] == 180 and info["contrast_stddev"] > 0

    # Real 2x2 video contact sheet inside Chanteh\temp\
    vid_path = tmp_path / "clip.mp4"
    subprocess.run(
        [tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=4:size=320x180:rate=10", str(vid_path)],
        check=True,
    )
    out_sheet = ROOT / "temp" / "_test_vision_grid.png"
    try:
        sheet_info = vision_probe.video_contact_sheet(vid_path, out_sheet)
        assert out_sheet.is_file() and sheet_info["width"] == 960 and sheet_info["height"] > 200
    finally:
        if out_sheet.exists():
            out_sheet.unlink()

    # Containment guard: refusing output outside Chanteh root
    with pytest.raises(ValueError):
        vision_probe.video_contact_sheet(vid_path, tmp_path / "escape.png")


def test_youtube_id_extractor():
    sys.path.insert(0, str(ROOT / ".agent" / "skills" / "youtube-browser-research" / "scripts"))
    import yt_inspect

    assert yt_inspect.extract_video_id("https://www.youtube.com/watch?v=n7joFjOBWKw") == "n7joFjOBWKw"
    assert yt_inspect.extract_video_id("https://youtu.be/n7joFjOBWKw?t=12") == "n7joFjOBWKw"
    assert yt_inspect.extract_video_id("https://www.youtube.com/shorts/n7joFjOBWKw") == "n7joFjOBWKw"
    assert yt_inspect.extract_video_id("n7joFjOBWKw") == "n7joFjOBWKw"


async def test_local_mcp_servers_stdio_handshake_and_tools():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    py = str(ROOT / "venv" / "Scripts" / "python.exe")

    # 1. Verify chanteh-workspace MCP server over real stdio JSON-RPC
    ws_params = StdioServerParameters(
        command=py,
        args=["-B", str(ROOT / "mcp_servers" / "chanteh_workspace_mcp.py")],
    )
    async with stdio_client(ws_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = {t.name for t in (await session.list_tools()).tools}
            assert {"list_workspace_files", "read_workspace_file", "sqlite_summary", "telegram_api_limits", "bot_runtime_status"} <= tools

            res_tg = await session.call_tool("telegram_api_limits", {})
            tg_txt = res_tg.content[0].text
            assert "Bot API 10.5" in tg_txt and "64 bytes" in tg_txt

            res_db = await session.call_tool("sqlite_summary", {})
            db_data = json.loads(res_db.content[0].text)
            assert "exists" in db_data

            # Path traversal guard inside workspace MCP
            res_escape = await session.call_tool("read_workspace_file", {"rel_path": "../../Windows/win.ini"})
            assert getattr(res_escape, "is_error", False) or "Access denied" in res_escape.content[0].text

    # 2. Verify chanteh-research MCP server over real stdio JSON-RPC + SSRF guard
    rs_params = StdioServerParameters(
        command=py,
        args=["-B", str(ROOT / "mcp_servers" / "chanteh_research_mcp.py")],
    )
    async with stdio_client(rs_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = {t.name for t in (await session.list_tools()).tools}
            assert {"fetch_webpage_text", "github_repo_info", "youtube_transcript", "youtube_video_info", "live_market_snapshot"} <= tools

            res_ssrf = await session.call_tool("fetch_webpage_text", {"url": "http://127.0.0.1:8080/secret"})
            assert "Blocked" in res_ssrf.content[0].text

    # 3. Verify chanteh-vision ("eyes") MCP server over real stdio JSON-RPC + containment guard
    vs_params = StdioServerParameters(
        command=py,
        args=["-B", str(ROOT / "mcp_servers" / "chanteh_vision_mcp.py")],
    )
    async with stdio_client(vs_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = {t.name for t in (await session.list_tools()).tools}
            assert {"inspect_image_metrics", "extract_video_contact_sheet", "compare_image_quality", "compare_audio_loudness"} <= tools

            res_esc = await session.call_tool("inspect_image_metrics", {"rel_or_abs_path": "../../Windows/win.ini"})
            assert getattr(res_esc, "is_error", False) or "Access denied" in res_esc.content[0].text
