import pytest

from depwatch.cli import main, names_from_manifest


def test_manifest_reader_accepts_a_utf8_bom(tmp_path):
    manifest = tmp_path / "package.json"
    manifest.write_text('{"dependencies": {"express": "^5"}}', encoding="utf-8-sig")

    assert names_from_manifest(manifest) == ["express"]


@pytest.mark.parametrize("command", ["ingest", "advisories"])
@pytest.mark.parametrize(
    ("contents", "message"),
    [
        ("[]", "expected a JSON object"),
        ('{"dependencies": ["express"]}', "dependencies must be an object"),
        ("{", "Expecting property name"),
    ],
)
def test_cli_reports_a_malformed_manifest(tmp_path, capsys, command, contents, message):
    manifest = tmp_path / "package.json"
    manifest.write_text(contents, encoding="utf-8")

    assert main([command, "--from-manifest", str(manifest)]) == 2
    assert f"could not read manifest: {message}" in capsys.readouterr().err
