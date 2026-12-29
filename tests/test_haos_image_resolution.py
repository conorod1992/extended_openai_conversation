"""Board-only releases must not break validation on the OVA machine."""

import pytest

from ci.resolve_haos_image import select_image


def release(tag, *, vm=True, **flags):
    return {
        "tag_name": tag,
        "assets": [{
            "name": f"haos_ova-{tag}.qcow2.xz" if vm else f"haos_rpi5-64-{tag}.img.xz",
            "browser_download_url": f"https://example.test/{tag}",
        }],
        **flags,
    }


def test_newest_supported_stable_image_skips_board_only_and_prerelease():
    assert select_image([
        release("18.5", vm=False),
        release("18.5.rc1", prerelease=True),
        release("18.4"),
        release("18.3"),
    ]) == ("18.4", "https://example.test/18.4", "haos_ova-18.4.qcow2.xz")


def test_missing_or_draft_image_is_not_certified():
    assert select_image([release("18.5", vm=False), release("18.4", draft=True)]) is None


def test_ambiguous_release_fails_instead_of_selecting_arbitrarily():
    data = release("18.4")
    data["assets"] *= 2
    with pytest.raises(ValueError, match="Ambiguous"):
        select_image([data])


def test_haos_release_lookup_retries_same_page(monkeypatch, capsys):
    from io import BytesIO
    from unittest.mock import Mock
    from urllib.error import HTTPError

    from ci import resolve_ha_test_plugin, resolve_haos_image

    monkeypatch.setenv("GH_TOKEN", "test-token")
    opening = Mock(side_effect=[
        HTTPError("https://example.test", 503, "", {}, None),
        BytesIO(b'[{"tag_name":"1","assets":[{"name":"haos_ova-1.qcow2.xz","browser_download_url":"test"}]}]'),
    ])
    monkeypatch.setattr(resolve_haos_image, "urlopen", opening)
    monkeypatch.setattr(resolve_ha_test_plugin, "sleep", Mock())
    resolve_haos_image.main()
    assert opening.call_args_list[0] == opening.call_args_list[1]
    result = capsys.readouterr()
    assert result.out.splitlines() == ["1", "test", "haos_ova-1.qcow2.xz"]
    assert "test-token" not in result.err


def test_download_step_only_flags_transient_errors(tmp_path):
    import os
    from pathlib import Path
    import shutil
    import subprocess

    import yaml

    if not shutil.which("bash") or os.name != "posix":
        pytest.skip("Workflow shell requires POSIX bash")
    path = Path(".github/workflows/haos-supervisor-vm-acceptance.yml")
    steps = yaml.safe_load(path.read_text())["jobs"]["haos-supervisor"]["steps"]
    script = next(step["run"] for step in steps if step.get("id") == "download")
    assert "--retry 4" in script and "--retry-max-time 240" in script
    output = tmp_path / "output"
    disk = tmp_path / "haos-vm/haos.qcow2.xz"
    for status, code, transient in [(429, 22, True), (404, 22, False), (0, 60, False),
                                     (0, 28, True), (200, 0, False)]:
        output.write_text("")
        stub = f'curl() {{ echo {status}; echo data > "$WORK/haos.qcow2.xz.part"; return {code}; }}\n'
        result = subprocess.run(
            ["bash", "-c", stub + script],
            env={**os.environ, "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(output),
                 "HAOS_URL": "https://example.test"},
            check=False,
        )
        assert result.returncode == code
        assert output.read_text() == ("transient_read=true\n" if transient else "")
        assert disk.exists() == (code == 0)
