import json

from repobrain_engine.config import reset_settings, settings
from repobrain_engine.mcp_client import MCPClientManager


def test_mcp_config_relative_path_is_anchored_to_project_root(tmp_path, monkeypatch):
    config_dir = tmp_path / "configs"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / "mcp_servers.json"
    config_path.write_text(
        json.dumps(
            {
                "servers": [
                    {
                        "name": "demo",
                        "transport": "stdio",
                        "command": "echo",
                        "args": ["ok"],
                        "enabled": True,
                        "env": {},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    reset_settings()
    monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))

    manager = MCPClientManager(config_path="configs/mcp_servers.json")
    configs = manager._load_server_configs()

    assert len(configs) == 1
    assert configs[0].name == "demo"
