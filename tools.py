import httpx
from dotenv import load_dotenv
import os
from langchain_core.tools import tool
import base64
import difflib
import re
import unicodedata
from openai import OpenAI
import requests
import psycopg
import json
import cohere
from urllib.parse import quote, unquote

load_dotenv()
client = httpx.AsyncClient()

GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
owner = os.getenv("GITHUB_OWNER")
repo = os.getenv("GITHUB_REPO")

openai_api_key = os.getenv("OPENAI_API_TOKEN")
reranker_api_key = os.getenv("COHERE_API_KEY")


##---Helpers---
openai_client = None


def get_openai_client():
    """Return the cached OpenAI client, creating it on first call."""
    global openai_client
    if openai_client is None:
        openai_client = OpenAI(api_key=openai_api_key)
    return openai_client


reranker_client = None


def get_reranker_client():
    """Return the cached Cohere client, creating it on first call."""
    global reranker_client
    if reranker_client is None:
        reranker_client = cohere.ClientV2(api_key=reranker_api_key)
    return reranker_client


def get_db_connection():
    return psycopg.connect(
        host=os.getenv("DB_HOST"),
        dbname=os.getenv("DB_NAME"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        port=os.getenv("DB_PORT"),
    )


# What the agent may touch inside the knowledge base repo. Everything else
# (.claude/, .github/, scripts) is code that runs on the owner's machine or in CI,
# and the path below comes from the model, which a prompt injection can steer.
READABLE = ["CLAUDE.md", "Base de conhecimento", "projetos", "memory", "convencoes", "infra"]
WRITABLE = ["Base de conhecimento"]


def safe_path(path: str, allowed_folders: list[str]) -> str:
    """
    Check a path chosen by the model and return it ready to go into the GitHub URL.
    Raises ValueError when the path could leave the allowed folders.
    """
    # the model often ends a folder with "/" - same folder, so accept it
    path = path.removesuffix("/")

    # ".." walks up the URL and out of /contents/ (other routes, other repos);
    # an empty segment covers "", a leading "/" and "a//b"
    segments = path.split("/")
    for segment in segments:
        if segment in ("", ".", ".."):
            raise ValueError(f"Path not allowed: {path!r}")

    # "?" and "#" would end the URL path and start a query the model controls;
    # "%" could hide any of the characters above (%2e%2e = ".."); "\" is not a
    # separator on GitHub, so no real path here has one
    for character in "?#%\\":
        if character in path:
            raise ValueError(f"Path not allowed: {path!r}")

    # comparing whole segments, so "projetos-x" does not pass as "projetos"
    inside_allowed_folder = False
    for folder in allowed_folders:
        if path == folder or path.startswith(folder + "/"):
            inside_allowed_folder = True
    if not inside_allowed_folder:
        raise ValueError(f"Path not allowed: {path!r}. Allowed: {allowed_folders}")

    # encode spaces and accents ourselves, so the URL sent is exactly the one checked
    return quote(path, safe="/")


COUNT_MARK = "\n\n[counted by the tool, not part of the file - to list them all, answer with this numbered list, same order and numbers, no regrouping]"


def count_items(text: str) -> str:
    """
    Count and name the sections and table rows of a markdown file. A small model that
    reads 24 items may answer 23, so the count comes from here. "" when the file has
    no long list.
    """
    groups = {}
    last_header = ""
    inside_code = False
    for line in text.splitlines():
        if line.startswith("```"):
            inside_code = not inside_code
        elif inside_code:
            continue
        elif line.startswith("#"):
            level, _, last_header = line.partition(" ")
            groups.setdefault(f'sections "{level}"', []).append(last_header)
        elif line.startswith("|"):
            rows = groups.setdefault(f'rows in the table under "{last_header}"', [])
            if set(line) <= set("|-: "):
                rows.pop()  # the line above the |---| is the column names, not an item
            else:
                rows.append(line.split("|")[1].strip())

    result = ""
    for kind, names in groups.items():
        if len(names) > 5:
            numbered = "\n".join(f"{n}. {name}" for n, name in enumerate(names, 1))
            result += (
                f"\n{len(names)} {kind}:\n{numbered}\n"
                f"A complete answer about these has {len(names)} numbered lines, 1 to {len(names)}.\n"
            )
    return COUNT_MARK + result if result else ""


@tool
async def read(path: str) -> str:
    """
    Read a file from GitHub and return its contents as text.
    Use it only when you already know the file's exact path (e.g. it came from
    CLAUDE.md, from `search`, or the user named the file). Never guess a path.
    """
    path = safe_path(path, READABLE)
    url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}"

    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github.raw",
    }

    response = await client.get(
        url=url,
        headers=headers,
    )

    response.raise_for_status()

    return response.text + count_items(response.text)


@tool
async def list_files(path: str = "") -> str:
    """
    List the files inside a folder and return their paths.
    Use it only when you already know the specific folder you need to walk. Don't
    know the path? Read CLAUDE.md first - never guess a folder.
    Leaving "path" empty lists the root of the repo.
    """

    if path == "":
        url = f"https://api.github.com/repos/{owner}/{repo}/contents"
    else:
        path = safe_path(path, READABLE)
        url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}"

    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github.json",
    }

    params = {"ref": "main"}

    response = await client.get(url=url, headers=headers, params=params)

    response.raise_for_status()

    data = response.json()

    result = ""
    for items in data:
        for key, value in items.items():
            if key == "path":
                result = result + f"{value}\n"

    return result


async def get_file(path: str) -> dict | None:
    """Return the file as GitHub describes it (sha + base64 content), or None if it does not exist."""
    response = await client.get(
        url=f"https://api.github.com/repos/{owner}/{repo}/contents/{path}",
        headers={
            "Authorization": f"Bearer {GITHUB_TOKEN}",
            "Accept": "application/vnd.github+json",
        },
    )
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 404:
            return None
        raise
    return response.json()


async def commit_file(path: str, content: str, commit_message: str, existing: dict | None) -> str:
    """Commit the whole content of a file and return its path."""
    body = {
        "message": commit_message,
        "content": base64.b64encode(content.encode("utf-8")).decode("utf-8"),
    }
    # GitHub only accepts an update that names the version it replaces
    if existing is not None:
        body["sha"] = f"{existing['sha']}"

    response = await client.put(
        url=f"https://api.github.com/repos/{owner}/{repo}/contents/{path}",
        headers={
            "Authorization": f"Bearer {GITHUB_TOKEN}",
            "Content-Type": "application/json",
        },
        json=body,
    )
    response.raise_for_status()
    return response.json()["content"]["path"]


def indexed_paths() -> list[str]:
    """Every file of the knowledge base, from the search index."""
    with get_db_connection() as conn:
        return [path for (path,) in conn.execute("SELECT path FROM knowledge_base_ai.files")]


def writable_path(path: str) -> str:
    if not path.endswith(".md"):
        raise ValueError(f"Path not allowed: {path!r}. Only .md files can be written.")
    return safe_path(path, WRITABLE)


@tool
async def add_note(path: str, note: str) -> str:
    """
    Save something the user wants to keep: a note, reminder, appointment, idea, fact
    or decision. This is the tool for "note", "write down", "remember", "remind me",
    "add to my list": the knowledge base is the user's notebook and agenda.
    Adds the text to the end of the file and keeps everything already in it.
    Nothing is saved until this tool answers "Saved".
    path: an existing .md file inside "Base de conhecimento/" whose subject fits the
    note. CLAUDE.md (the map of the repo) says which file is for what: read it first,
    never guess the name.
    note: only the new text, written like the lines already in the file.
    """
    path = writable_path(path)
    existing = await get_file(path)
    # a guessed name would become a new file nobody reads, so it is an error, not a new file
    if existing is None:
        similar = difflib.get_close_matches(unquote(path), indexed_paths(), n=3, cutoff=0.6)
        raise ValueError(
            f"NOTHING WAS SAVED: {unquote(path)!r} does not exist. Did you mean one of {similar}? "
            "Otherwise read CLAUDE.md to find the right file. Call add_note again."
        )
    current = base64.b64decode(existing["content"]).decode("utf-8")
    content = f"{current.rstrip()}\n{note}\n"

    saved_path = await commit_file(path, content, f"add note to {unquote(path)}", existing)
    return f"Saved in {saved_path}"


@tool
async def write(
    path: str,
    content: str,
    commit_message: str,
) -> str:
    """
    Replace the whole content of a file, or create one.
    Use it to correct, reorganize or delete text that is already in a file; to only
    add something new, use `add_note`.
    Important: read the file first. "content" must carry the whole file, not just the
    part that changed - whatever is left out is deleted.
    Only .md files inside "Base de conhecimento/" can be written.
    """
    path = writable_path(path)
    content = content.split(COUNT_MARK)[0]
    return await commit_file(path, content, commit_message, await get_file(path))


def find_chunks(query: str) -> list[tuple]:
    """
    Hybrid search over the indexed knowledge base: (header, content, path, score), best first.
    # embeds the question
    # query Postgres for the top 20 chunks by similarity to the question
    # turn the question into an FTS query and take the top 20 by FTS rank
    # fuse both rankings
    # sends the fused set to the Cohere rerank API
    # Returns top 5 Chunks
    """

    conn = get_db_connection()
    cur = conn.cursor()
    try:
        response = get_openai_client().embeddings.create(
            model="text-embedding-3-small", input=query
        )
        vectorized_query = response.data[0].embedding

        ## Single query: top 20 by vector similarity + top 20 by FTS rank, fused by RRF
        cur.execute(
            """
      WITH vector_rank AS (
       SELECT id, ROW_NUMBER() OVER (ORDER BY embedding <=> %s::vector) AS rank
       FROM knowledge_base_ai.chunks
       ORDER BY embedding <=> %s::vector
       LIMIT 20
      ),
      fts_rank AS(
       SELECT id, ROW_NUMBER() OVER (ORDER BY ts_rank(content_tsv, plainto_tsquery('simple', %s)) DESC) AS rank
       FROM knowledge_base_ai.chunks
       WHERE content_tsv @@ plainto_tsquery('simple', %s)
       ORDER BY ts_rank(content_tsv, plainto_tsquery('simple', %s)) DESC
       LIMIT 20
      )
      SELECT chunks.header, chunks.content, files.path, SUM(1.0 / (60 + combined.rank)) AS rrf_score
      FROM (
       SELECT id, rank FROM vector_rank
       UNION ALL
       SELECT id, rank FROM fts_rank
       ) AS combined
       JOIN knowledge_base_ai.chunks ON chunks.id = combined.id
       JOIN knowledge_base_ai.files ON chunks.file_id = files.id
       GROUP BY chunks.id, chunks.header, chunks.content, files.path
       ORDER BY rrf_score DESC
       LIMIT 20;
      """,
            (vectorized_query, vectorized_query, query, query, query),
        )

        top_20_chunks_by_rrf = cur.fetchall()

        documents = []
        for chunk in top_20_chunks_by_rrf:
            documents.append(chunk[1])

        response = get_reranker_client().rerank(
            model="rerank-v3.5",
            query=query,
            documents=documents,
            top_n=5,
        )

        top_5_documents = [
            top_20_chunks_by_rrf[result.index] for result in response.results
        ]

        conn.commit()
        return top_5_documents
    finally:
        conn.close()


def plain(text: str) -> str:
    """Lower case, no accents: "Endereço" and "endereco" are the same word."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def file_texts(paths: list[str]) -> dict[str, str]:
    """The whole indexed text of each file."""
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT files.path, string_agg(coalesce(chunks.header, '') || ' ' || chunks.content, ' ')
            FROM knowledge_base_ai.files
            JOIN knowledge_base_ai.chunks ON chunks.file_id = files.id
            WHERE files.path = ANY(%s)
            GROUP BY files.path
            """,
            (paths,),
        )
        return dict(rows.fetchall())


def label_results(query: str, results: list[tuple[str, str]]) -> tuple[list[str], str]:
    """
    Search always returns the closest results, even when what was asked does not exist, and
    the model then gives the neighbour's data. Code can tell for sure which names of the
    query a result does not have. Only capitalized words: the others are synonyms the model
    added to help the search.
    results: (path, text). Returns one label per result and a warning ("" when not needed).
    """
    names = list(dict.fromkeys(re.findall(r"\b[A-ZÀ-Ý]\w{2,}", query)))
    labels = []
    never_found = set(names)
    for path, text in results:
        searchable = plain(f"{path} {text}")
        absent = [name for name in names if plain(name) not in searchable]
        never_found &= set(absent)
        labels.append(f"{path} - it is not about {', '.join(absent)}" if absent else path)

    if not never_found:
        return labels, ""
    return labels, (
        f"\n\nNOT FOUND in any result: {', '.join(n for n in names if n in never_found)}. If that "
        "is the name of what the user asked about, the knowledge base does not have it: answer "
        "that you do not have it. Never give the data of another one in its place."
    )


@tool
def search(query: str, needs_every_item: bool) -> str:
    """
    Search the whole knowledge base by meaning and by keyword. The DEFAULT tool: use
    it first to find a fact, or to find which file holds the answer.
    query: the subject in a few words, with synonyms, in the user's language. No answer?
    Search one more time with other words; still nothing, say you do not have it.
    needs_every_item: true when a right answer depends on seeing ALL the items: a list
    ("what are my...", "which ones..."), a count, a total, the most/least. You get the
    files to `read` in full. false for one fact (an ID, a number, a name, a date), a
    reason or a how-to: you get the 5 best excerpts, which are only part of the files.
    """
    chunks = find_chunks(query)
    if needs_every_item:
        # with excerpts in hand a small model answers "all" from them, so it gets none
        paths = list(dict.fromkeys(path for _header, _content, path, _score in chunks))
        texts = file_texts(paths)
        labels, warning = label_results(query, [(path, texts[path]) for path in paths])
        return (
            "Files that mention it, best first:\n" + "\n".join(labels) + "\n\n`read` the one that "
            "holds the full list. None looks like it? `read` CLAUDE.md, the map of the repo, "
            "which says the file of each subject." + warning
        )

    labels, warning = label_results(
        query, [(path, f"{header} {content}") for header, content, path, _score in chunks]
    )
    excerpts = [
        f"[excerpt of {label}]\n{header}\n{content}"
        for label, (header, content, _path, _score) in zip(labels, chunks)
    ]
    return "\n\n---\n\n".join(excerpts) + warning


tools = [read, list_files, add_note, write, search]
