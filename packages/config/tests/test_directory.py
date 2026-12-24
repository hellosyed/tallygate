"""Reading a directory of config documents (ADR 0022)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from tallygate.config import directory
from tallygate.config.directory import ConfigFilesError, read_config_files
from tallygate.config.documents import Credential, Team

EXAMPLE = Path(__file__).parents[3] / "examples" / "config" / "acme.yaml"

TEAM = """\
apiVersion: tallygate.dev/v1alpha1
kind: Team
metadata:
  name: {name}
spec: {{}}
"""

CREDENTIAL = """\
apiVersion: tallygate.dev/v1alpha1
kind: Credential
metadata:
  name: upstream
spec:
  valueFrom:
    file: {path}
"""


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def names(directory: Path) -> list[str]:
    return [placed.document.metadata.name for placed in read_config_files(directory).documents]


def test_every_yaml_file_is_read_in_order_of_path(tmp_path: Path) -> None:
    write(tmp_path / "b.yaml", TEAM.format(name="second"))
    write(tmp_path / "a" / "z.yml", TEAM.format(name="first"))
    write(tmp_path / "c.txt", "not config")
    assert names(tmp_path) == ["first", "second"]


def test_hidden_files_and_directories_are_skipped(tmp_path: Path) -> None:
    """Kubernetes mounts a ConfigMap through hidden `..data` directories, with links beside."""
    data = tmp_path / "..2026_12_25"
    write(data / "teams.yaml", TEAM.format(name="search"))
    (tmp_path / "..data").symlink_to(data.name)
    (tmp_path / "teams.yaml").symlink_to(Path("..data") / "teams.yaml")
    write(tmp_path / ".draft.yaml", TEAM.format(name="draft"))
    assert names(tmp_path) == ["search"]


def test_several_documents_in_one_file(tmp_path: Path) -> None:
    write(tmp_path / "teams.yaml", TEAM.format(name="one") + "---\n" + TEAM.format(name="two"))
    files = read_config_files(tmp_path)
    assert [placed.where for placed in files.documents] == [
        "teams.yaml, document 1",
        "teams.yaml, document 2",
    ]
    assert all(isinstance(placed.document, Team) for placed in files.documents)


def test_empty_documents_are_skipped(tmp_path: Path) -> None:
    write(tmp_path / "teams.yaml", "---\n# nothing yet\n---\n" + TEAM.format(name="one"))
    assert names(tmp_path) == ["one"]


@pytest.mark.parametrize("make", ["missing", "file", "empty", "comments only"])
def test_a_directory_without_documents_is_refused(tmp_path: Path, make: str) -> None:
    """Loading it would delete the whole config."""
    directory = tmp_path / "config"
    if make == "file":
        directory.write_text("")
    elif make != "missing":
        directory.mkdir()
        if make == "comments only":
            write(directory / "teams.yaml", "# none\n")
    with pytest.raises(ConfigFilesError, match="config"):
        read_config_files(directory)


def test_an_invalid_document_is_named(tmp_path: Path) -> None:
    write(tmp_path / "teams.yaml", TEAM.format(name="one") + "---\nkind: Team\n")
    with pytest.raises(ConfigFilesError, match=r"teams\.yaml, document 2: "):
        read_config_files(tmp_path)


def test_bad_yaml_is_named(tmp_path: Path) -> None:
    write(tmp_path / "teams.yaml", "kind: [Team\n")
    with pytest.raises(ConfigFilesError, match=r"teams\.yaml: "):
        read_config_files(tmp_path)


def test_a_key_twice_in_a_mapping_is_refused(tmp_path: Path) -> None:
    """PyYAML would keep the last of the two without a word."""
    write(tmp_path / "teams.yaml", TEAM.format(name="one") + "kind: Team\n")
    with pytest.raises(ConfigFilesError, match="'kind' is there twice"):
        read_config_files(tmp_path)


def test_a_document_twice_is_refused_with_both_places(tmp_path: Path) -> None:
    write(tmp_path / "a.yaml", TEAM.format(name="one"))
    write(tmp_path / "b.yaml", TEAM.format(name="one"))
    with pytest.raises(
        ConfigFilesError, match=r"b\.yaml, document 1: .*Team 'one'.* a\.yaml, document 1"
    ):
        read_config_files(tmp_path)


def test_a_credential_secret_is_read_without_its_line_break(tmp_path: Path) -> None:
    secret = write(tmp_path / "secrets" / "upstream", "sk-from-a-file\n")
    write(tmp_path / "config" / "credentials.yaml", CREDENTIAL.format(path=secret))
    files = read_config_files(tmp_path / "config")
    assert isinstance(files.documents[0].document, Credential)
    assert files.secrets["upstream"].get_secret_value() == "sk-from-a-file"


def test_a_credential_secret_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UPSTREAM_KEY", "sk-from-the-environment")
    text = CREDENTIAL.replace("file: {path}", "env: UPSTREAM_KEY")
    write(tmp_path / "credentials.yaml", text)
    secret = read_config_files(tmp_path).secrets["upstream"]
    assert secret.get_secret_value() == "sk-from-the-environment"


def test_an_unreadable_secret_is_named_without_its_value(tmp_path: Path) -> None:
    write(tmp_path / "credentials.yaml", CREDENTIAL.format(path=tmp_path / "nowhere"))
    with pytest.raises(
        ConfigFilesError, match=r"credentials\.yaml, document 1: credential upstream: cannot read"
    ):
        read_config_files(tmp_path)


def test_the_fingerprint_follows_the_files_and_the_secrets(tmp_path: Path) -> None:
    secret = write(tmp_path / "secret", "one")
    write(tmp_path / "config" / "credentials.yaml", CREDENTIAL.format(path=secret))
    first = read_config_files(tmp_path / "config").fingerprint
    assert read_config_files(tmp_path / "config").fingerprint == first
    secret.write_text("two")
    second = read_config_files(tmp_path / "config").fingerprint
    assert second != first
    write(tmp_path / "config" / "teams.yaml", TEAM.format(name="one"))
    assert read_config_files(tmp_path / "config").fingerprint not in {first, second}


def test_the_fingerprint_does_not_hold_a_secret(tmp_path: Path) -> None:
    secret = write(tmp_path / "secret", "sk-visible")
    write(tmp_path / "config" / "credentials.yaml", CREDENTIAL.format(path=secret))
    files = read_config_files(tmp_path / "config")
    assert "sk-visible" not in repr(files)
    assert "sk-visible" not in files.fingerprint


@pytest.mark.parametrize(
    ("document", "message"),
    [
        (
            "kind: Project\nmetadata: {name: app}\nspec: {team: nobody}\n",
            "names the Team 'nobody', which no file has",
        ),
        (
            "kind: Provider\nmetadata: {name: up}\nspec: {type: openai, credential: nothing}\n",
            "names the Credential 'nothing', which no file has",
        ),
        (
            "kind: Budget\nmetadata: {name: cap}\n"
            "spec: {scope: {project: gone}, period: month, limitUsd: '10'}\n",
            "names the Project 'gone', which no file has",
        ),
    ],
)
def test_a_reference_to_what_no_file_has_is_refused(
    tmp_path: Path, document: str, message: str
) -> None:
    """Keys are not in the files, so a scope may name one; everything else must be there."""
    write(tmp_path / "x.yaml", "apiVersion: tallygate.dev/v1alpha1\n" + document)
    with pytest.raises(ConfigFilesError, match=rf"x\.yaml, document 1: {message}"):
        read_config_files(tmp_path)


def test_a_scope_may_name_a_key(tmp_path: Path) -> None:
    write(
        tmp_path / "x.yaml",
        "apiVersion: tallygate.dev/v1alpha1\nkind: Budget\nmetadata: {name: cap}\n"
        "spec: {scope: {key: abcd1234}, period: month, limitUsd: '10'}\n",
    )
    assert names(tmp_path) == ["cap"]


def test_the_example_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-example")
    shutil.copy(EXAMPLE, tmp_path / "acme.yaml")
    files = read_config_files(tmp_path)
    kinds = {placed.document.kind for placed in files.documents}
    assert {"Credential", "Provider", "Deployment", "Route", "Team", "Project"} <= kinds
    assert files.secrets["openai-key"].get_secret_value() == "sk-example"


def test_linked_directories_are_followed(tmp_path: Path) -> None:
    """A ConfigMap with nested paths links each directory to `..data`."""
    data = tmp_path / "..2026_12_25"
    write(data / "limits" / "teams.yaml", TEAM.format(name="search"))
    (tmp_path / "..data").symlink_to(data.name)
    (tmp_path / "limits").symlink_to(Path("..data") / "limits")
    assert names(tmp_path) == ["search"]


def test_a_link_back_up_is_refused(tmp_path: Path) -> None:
    write(tmp_path / "teams.yaml", TEAM.format(name="search"))
    (tmp_path / "loop").symlink_to(tmp_path)
    with pytest.raises(ConfigFilesError, match="leads back"):
        read_config_files(tmp_path)


def test_a_dangling_link_is_refused_rather_than_skipped(tmp_path: Path) -> None:
    """A document left out would be deleted from the store."""
    write(tmp_path / "teams.yaml", TEAM.format(name="search"))
    (tmp_path / "limits.yaml").symlink_to(tmp_path / "gone.yaml")
    with pytest.raises(ConfigFilesError, match=r"limits\.yaml: it is not a file"):
        read_config_files(tmp_path)


def test_a_directory_that_cannot_be_read_is_refused(tmp_path: Path) -> None:
    write(tmp_path / "teams.yaml", TEAM.format(name="search"))
    locked = tmp_path / "limits"
    write(locked / "budgets.yaml", TEAM.format(name="other"))
    locked.chmod(0)
    try:
        with pytest.raises(ConfigFilesError, match="cannot read"):
            read_config_files(tmp_path)
    finally:
        locked.chmod(0o700)


def test_files_that_change_while_they_are_read_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document moving from one file to another could otherwise be in neither."""
    write(tmp_path / "teams.yaml", TEAM.format(name="search"))
    reads = iter([[("teams.yaml", b"one")], [("teams.yaml", b"two")]])
    monkeypatch.setattr(directory, "_read_all", lambda _: next(reads))
    with pytest.raises(ConfigFilesError, match="changed while they were read"):
        read_config_files(tmp_path)


def test_a_yaml_error_names_the_place_without_quoting_the_file(tmp_path: Path) -> None:
    write(tmp_path / "teams.yaml", "kind: Team\nsecretish: [sk-in-the-file\n")
    with pytest.raises(ConfigFilesError, match=r"teams\.yaml: line \d+, column \d+: ") as error:
        read_config_files(tmp_path)
    assert "sk-in-the-file" not in str(error.value)


def test_a_value_yaml_cannot_hold_is_named(tmp_path: Path) -> None:
    write(tmp_path / "teams.yaml", TEAM.format(name="one") + "made: 2026-02-30\n")
    with pytest.raises(ConfigFilesError, match=r"teams\.yaml: ValueError"):
        read_config_files(tmp_path)
