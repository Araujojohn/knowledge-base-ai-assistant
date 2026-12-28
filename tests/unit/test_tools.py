import base64
import json

import tools
from tools import read, list_files, write
from unittest.mock import patch, AsyncMock, Mock
import pytest
import httpx


@pytest.mark.asyncio
@patch("tools.client.put", new_callable=AsyncMock)
@patch("tools.client.get", new_callable=AsyncMock)
async def test_write_tool_updates_file_correctly_when_sha_is_provided(
    mocked_client_get, mocked_client_put
):

    mocked_client_get.return_value = Mock()

    mocked_client_put.return_value = Mock()

    mocked_client_get.return_value.json.return_value = {"sha": 123}
    mocked_client_put.return_value.json.return_value = {
        "content": {"path": "test_file.md"}
    }

    result = await write.ainvoke(
        {
            "path": "Base de conhecimento/test_file.md",
            "content": "content for the update path",
            "commit_message": "update existing file",
        }
    )
    assert result == "test_file.md"
    assert mocked_client_put.call_args.kwargs["json"]["sha"] == "123"


@pytest.mark.asyncio
@patch("tools.client.put", new_callable=AsyncMock)
@patch("tools.client.get", new_callable=AsyncMock)
async def test_write_tool_creates_new_file_correctly_when_no_sha_is_provided(
    mocked_client_get, mocked_client_put
):

    request = Mock()
    response = Mock(status_code=404)

    mocked_client_get.return_value = Mock()
    mocked_client_put.return_value = Mock()
    mocked_client_get.return_value.raise_for_status.side_effect = httpx.HTTPStatusError(
        "any message", request=request, response=response
    )
    mocked_client_put.return_value.json.return_value = {
        "content": {"path": "test_file.md"}
    }

    result = await write.ainvoke(
        {
            "path": "Base de conhecimento/test_file.md",
            "content": "content for the create path",
            "commit_message": "create new file",
        }
    )
    assert result == "test_file.md"
    assert mocked_client_put.call_args.kwargs["json"]["message"] == "create new file"


# ---- safe_path: the path comes from the model and goes into the GitHub URL ----


@pytest.fixture
def requests_sent(monkeypatch):
    """Swap the module's HTTP client for one that only records method + URL (no network)."""
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.method, str(request.url)))
        if request.method == "PUT":
            return httpx.Response(201, json={"content": {"path": "x"}})
        # what GitHub answers when write looks up the sha of a file that does not exist yet
        if request.url.path.endswith("new-file.md"):
            return httpx.Response(404, request=request)
        return httpx.Response(200, json=[], request=request)

    monkeypatch.setattr(
        tools, "client", httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(tools, "owner", "OWNER")
    monkeypatch.setattr(tools, "repo", "REPO")
    return sent


CONTENTS = "https://api.github.com/repos/OWNER/REPO/contents"
WRITE_ARGS = {"content": "a", "commit_message": "m"}

PATHS_THAT_MUST_NOT_REACH_GITHUB = [
    (read, {"path": "../../../OTHER/REPO/contents/secret.md"}),
    (read, {"path": "../../../../user/repos"}),
    (read, {"path": "../actions/secrets"}),
    (read, {"path": "projetos/../../actions/secrets"}),
    (read, {"path": "projetos/x.md?ref=other-branch"}),
    (read, {"path": "projetos/x.md#fragment"}),
    (read, {"path": "projetos/%2e%2e/%2e%2e/actions/secrets"}),
    (read, {"path": "/projetos/x.md"}),
    (read, {"path": "\\projetos\\x.md"}),
    (read, {"path": "projetos//x.md"}),
    (read, {"path": "projetos/./x.md"}),
    (read, {"path": ""}),
    (read, {"path": ".claude/settings.json"}),
    (read, {"path": "projetos-other/x.md"}),
    (list_files, {"path": "../../../OTHER/REPO/contents"}),
    (list_files, {"path": ".github/workflows"}),
    (write, {"path": "../../../OTHER/REPO/contents/x.md", **WRITE_ARGS}),
    (write, {"path": "../collaborators/ATTACKER", **WRITE_ARGS}),
    (write, {"path": ".claude/settings.json", **WRITE_ARGS}),
    (write, {"path": ".claude/hooks/x.py", **WRITE_ARGS}),
    (write, {"path": ".github/workflows/x.yml", **WRITE_ARGS}),
    (write, {"path": "projetos/_lint.py", **WRITE_ARGS}),
    (write, {"path": "projetos/x.md", **WRITE_ARGS}),
    (write, {"path": "CLAUDE.md", **WRITE_ARGS}),
    (write, {"path": "Base de conhecimento/script.py", **WRITE_ARGS}),
    (write, {"path": "Base de conhecimento/../.claude/x.md", **WRITE_ARGS}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, args", PATHS_THAT_MUST_NOT_REACH_GITHUB)
async def test_path_outside_the_allowed_folders_sends_no_request(
    tool, args, requests_sent
):
    with pytest.raises(ValueError):
        await tool.ainvoke(args)
    assert requests_sent == []


@pytest.mark.asyncio
async def test_read_sends_the_allowed_path_encoded(requests_sent):
    await read.ainvoke({"path": "Base de conhecimento/x.md"})
    assert requests_sent == [("GET", f"{CONTENTS}/Base%20de%20conhecimento/x.md")]


@pytest.mark.asyncio
async def test_read_reaches_the_repo_map_and_the_other_readable_folders(requests_sent):
    await read.ainvoke({"path": "CLAUDE.md"})
    await read.ainvoke({"path": "projetos/TrustWise/Administração/x.md"})
    await read.ainvoke({"path": "memory/MEMORY.md"})
    await read.ainvoke({"path": "convencoes/autonomia.md"})
    await read.ainvoke({"path": "infra/postgres.md"})
    assert [url for _, url in requests_sent] == [
        f"{CONTENTS}/CLAUDE.md",
        f"{CONTENTS}/projetos/TrustWise/Administra%C3%A7%C3%A3o/x.md",
        f"{CONTENTS}/memory/MEMORY.md",
        f"{CONTENTS}/convencoes/autonomia.md",
        f"{CONTENTS}/infra/postgres.md",
    ]


@pytest.mark.asyncio
async def test_list_files_accepts_the_root_and_a_folder_ending_in_slash(requests_sent):
    await list_files.ainvoke({"path": ""})
    await list_files.ainvoke({"path": "Base de conhecimento/"})
    assert requests_sent == [
        ("GET", f"{CONTENTS}?ref=main"),
        ("GET", f"{CONTENTS}/Base%20de%20conhecimento?ref=main"),
    ]


@pytest.mark.asyncio
async def test_write_sends_get_and_put_to_the_same_encoded_path(requests_sent):
    await write.ainvoke(
        {"path": "Base de conhecimento/life-areas/new-file.md", **WRITE_ARGS}
    )
    url = f"{CONTENTS}/Base%20de%20conhecimento/life-areas/new-file.md"
    assert requests_sent == [("GET", url), ("PUT", url)]


# ---- add_note: a small model asked to rewrite the whole file either refuses or loses what was there ----


@pytest.fixture
def github_file(monkeypatch):
    """A fake GitHub holding files in memory: {path: text}. Records the commits it receives."""
    files, commits = {}, []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/contents/")[1]
        if request.method == "PUT":
            body = json.loads(request.content)
            files[path] = base64.b64decode(body["content"]).decode("utf-8")
            commits.append(body)
            return httpx.Response(200, json={"content": {"path": path}}, request=request)
        if path not in files:
            return httpx.Response(404, request=request)
        content = base64.b64encode(files[path].encode("utf-8")).decode("utf-8")
        return httpx.Response(200, json={"sha": "abc", "content": content}, request=request)

    monkeypatch.setattr(
        tools, "client", httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    return files, commits


@pytest.mark.asyncio
async def test_add_note_keeps_everything_that_was_in_the_file(github_file):
    files, commits = github_file
    path = "Base de conhecimento/lembretes.md"
    files[path] = "# Lembretes\n\n- renovar o seguro da casa\n"

    result = await tools.add_note.ainvoke({"path": path, "note": "- dentista às 15h"})

    assert files[path] == "# Lembretes\n\n- renovar o seguro da casa\n- dentista às 15h\n"
    assert commits[0]["sha"] == "abc"
    assert path in result


@pytest.mark.asyncio
async def test_add_note_refuses_a_file_that_does_not_exist(github_file, monkeypatch):
    """The model guessed "Lembretes.md" and the note went to a new file nobody reads."""
    _, commits = github_file
    monkeypatch.setattr(tools, "indexed_paths", lambda: [])
    with pytest.raises(ValueError, match="CLAUDE.md"):
        await tools.add_note.ainvoke({"path": "Base de conhecimento/Lembretes.md", "note": "- a"})
    assert commits == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["projetos/x.md", "Base de conhecimento/x.py", "Base de conhecimento/../CLAUDE.md"])
async def test_add_note_writes_only_where_write_can(path, github_file):
    _, commits = github_file
    with pytest.raises(ValueError):
        await tools.add_note.ainvoke({"path": path, "note": "a"})
    assert commits == []


# ---- search: the model took 5 excerpts for the whole file and answered "all" with 3 of 24 projects ----


CHUNKS = [
    ("## Alpha", "client: one", "projetos/indice.md", 0.03),
    ("## Beta", "client: two", "infra/x.md", 0.02),
    ("## Gamma", "client: three", "projetos/indice.md", 0.01),
]


def test_search_for_a_fact_returns_excerpts_labelled_with_their_file(monkeypatch):
    monkeypatch.setattr(tools, "find_chunks", lambda query: CHUNKS)

    result = tools.search.invoke({"query": "alpha client", "needs_every_item": False})

    assert "[excerpt of projetos/indice.md]" in result and "[excerpt of infra/x.md]" in result
    assert "## Alpha" in result and "client: two" in result


def test_search_for_every_item_returns_the_files_to_read_and_no_excerpt(monkeypatch):
    """With excerpts in hand the model answered "all" from them, even when warned they were partial."""
    monkeypatch.setattr(tools, "find_chunks", lambda query: CHUNKS)
    monkeypatch.setattr(tools, "file_texts", lambda paths: dict.fromkeys(paths, ""))

    result = tools.search.invoke({"query": "projects", "needs_every_item": True})

    assert result.count("projetos/indice.md") == 1 and "infra/x.md" in result
    assert "client:" not in result
    assert "CLAUDE.md" in result


# ---- read: the model read all 24 projects and still answered 23; counting is a job for code ----


def test_count_items_counts_sections_and_table_rows_by_name():
    sections = "# Index\n" + "".join(f"## P{n}\ntext\n" for n in range(1, 8))
    table = "# Active\n| Name | Cost |\n|---|---|\n" + "".join(f"| T{n} | {n} |\n" for n in range(1, 9))
    code = "```bash\n" + "# comment\n" * 9 + "```\n"

    result = tools.count_items(sections + table + code)

    assert "7 sections" in result and "1. P1\n" in result and "7. P7\n" in result
    assert '8 rows in the table under "Active"' in result and "8. T8\n" in result
    assert "Name" not in result and "comment" not in result


def test_count_items_says_nothing_about_short_files():
    assert tools.count_items("# Title\n## A\ntext\n## B\n") == ""


@pytest.mark.asyncio
async def test_the_count_shown_by_read_never_goes_back_into_the_file(monkeypatch):
    """`write` receives the whole file rewritten by the model, which copies what `read` showed."""
    text = "".join(f"## P{n}\n" for n in range(9))
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            sent.append(base64.b64decode(json.loads(request.content)["content"]).decode("utf-8"))
            return httpx.Response(200, json={"content": {"path": "x"}}, request=request)
        if "raw" in request.headers["Accept"]:
            return httpx.Response(200, text=text, request=request)
        return httpx.Response(200, json={"sha": "abc"}, request=request)

    monkeypatch.setattr(tools, "client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    path = "Base de conhecimento/x.md"

    shown = await read.ainvoke({"path": path})
    await write.ainvoke({"path": path, "content": shown, "commit_message": "m"})

    assert "9 sections" in shown
    assert sent == [text]


# ---- absent names: search always returns the closest chunks, and the model gave the neighbour's account ID ----


ACCOUNTS = [
    ("## Conta", "Renault Jorlan DF: act_1", "clientes/renault.md", 0.03),
    ("## Rivais", "Honda, Toyota", "concorrentes.md", 0.02),
]


def test_search_says_which_asked_name_is_in_no_result(monkeypatch):
    monkeypatch.setattr(tools, "find_chunks", lambda query: ACCOUNTS)
    result = tools.search.invoke({"query": "Subaru Jorlan DF conta", "needs_every_item": False})
    assert "NOT FOUND in any result: Subaru." in result


def test_each_excerpt_says_which_asked_name_it_does_not_have(monkeypatch):
    """"Honda" in a list of competitors hid the warning, and Renault's ID was given as Honda's."""
    monkeypatch.setattr(tools, "find_chunks", lambda query: ACCOUNTS)
    result = tools.search.invoke({"query": "Honda Jorlan DF conta", "needs_every_item": False})
    assert "[excerpt of clientes/renault.md - it is not about Honda]" in result
    assert "[excerpt of concorrentes.md - it is not about Jorlan]" in result


def test_each_file_says_which_asked_name_it_does_not_have_anywhere(monkeypatch):
    monkeypatch.setattr(tools, "find_chunks", lambda query: ACCOUNTS)
    monkeypatch.setattr(tools, "file_texts", lambda paths: {
        "clientes/renault.md": "Renault Jorlan DF: act_1", "concorrentes.md": "Honda e Jorlan"})
    result = tools.search.invoke({"query": "Honda Jorlan DF conta", "needs_every_item": True})
    assert "clientes/renault.md - it is not about Honda\n" in result
    assert "concorrentes.md\n" in result


def test_search_does_not_flag_synonyms_or_names_written_without_accent(monkeypatch):
    """Flagging every absent word made the model deny things that were in the excerpts."""
    chunks = [("## Exames", "vitamina D 34 (Goiania)", "corpo/saude.md", 0.03)]
    monkeypatch.setattr(tools, "find_chunks", lambda query: chunks)
    result = tools.search.invoke({"query": "níveis de vitamina D exames Goiânia Saúde", "needs_every_item": False})
    assert "NOT FOUND" not in result and "not about" not in result


@pytest.mark.asyncio
async def test_add_note_on_a_wrong_path_suggests_the_files_that_exist(github_file, monkeypatch):
    """Without a suggestion the model tried the same wrong path twice and then said it had saved."""
    monkeypatch.setattr(
        tools, "indexed_paths",
        lambda: ["Base de conhecimento/ideias.md", "Base de conhecimento/financas/financas.md"],
    )
    with pytest.raises(ValueError, match=r"Did you mean.*Base de conhecimento/ideias\.md"):
        await tools.add_note.ainvoke({"path": "Base de conhecimento/ideias/ideias.md", "note": "- a"})
