"""
Tropebook - Research Knowledge Base
Stores links, summaries, and relationships for building extended knowledge graphs.
"""

import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any
from core.paths import data_root


class SourceType(Enum):
    BRAVE_SEARCH = "brave_search"
    GOOGLE_DEEP_RESEARCH = "google_deep_research"
    WEB_RESEARCHER_MCP = "web_researcher_mcp"
    MANUAL = "manual"
    SCRAPED = "scraped"
    IMPORTED = "imported"


@dataclass
class Citation:
    title: str
    url: str
    summary: str = ""
    source: str = ""
    tags: list[str] = field(default_factory=list)
    entities: list[str] = field(default_factory=list)
    relationships: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    last_accessed: str = ""
    access_count: int = 0
    source_type: str = SourceType.MANUAL.value
    metadata: dict = field(default_factory=dict)
    # #40: stored-prompt-injection markers found in `summary` at write time
    # -- flag, don't block. Own field rather than folded into `metadata`,
    # matching this codebase's preference for explicit typed fields.
    content_flags: list[dict] = field(default_factory=list)

    def to_dict(self, id: str = None) -> dict:
        d = asdict(self)
        if id:
            d["id"] = id
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "Citation":
        data.pop("id", None)
        return cls(**data)


@dataclass
class KnowledgeGraph:
    nodes: dict[str, dict] = field(default_factory=dict)
    edges: list[dict] = field(default_factory=list)

    def add_node(self, node_id: str, node_type: str, data: dict):
        self.nodes[node_id] = {"type": node_type, "data": data, "connections": []}

    def add_edge(
        self, from_id: str, to_id: str, relationship: str, weight: float = 1.0
    ):
        edge = {
            "from": from_id,
            "to": to_id,
            "relationship": relationship,
            "weight": weight,
            "created": datetime.now(timezone.utc).isoformat(),
        }
        self.edges.append(edge)
        if from_id in self.nodes:
            self.nodes[from_id]["connections"].append(to_id)
        if to_id in self.nodes:
            self.nodes[to_id]["connections"].append(from_id)


class Tropebook:
    def __init__(self, storage_path: str = "memory/tropebook/"):
        self.storage_path = Path(storage_path)
        if not self.storage_path.is_absolute():
            # Resolve relative to this file's location (project root)
            self.storage_path = data_root() / self.storage_path
        self.storage_path.mkdir(parents=True, exist_ok=True)
        self.citations_file = self.storage_path / "citations.json"
        self.graph_file = self.storage_path / "graph.json"
        self.index_file = self.storage_path / "index.json"
        self.citations: dict[str, Citation] = {}
        self.graph = KnowledgeGraph()
        self._load()

    def _load(self):
        if self.citations_file.exists():
            with open(self.citations_file) as f:
                data = json.load(f)
                self.citations = {k: Citation.from_dict(v) for k, v in data.items()}
        if self.graph_file.exists():
            with open(self.graph_file) as f:
                data = json.load(f)
                self.graph = KnowledgeGraph(
                    nodes=data.get("nodes", {}), edges=data.get("edges", [])
                )
        if self.index_file.exists():
            with open(self.index_file) as f:
                self._index = json.load(f)
        else:
            self._build_index()

    def _build_index(self):
        self._index = {"by_url": {}, "by_tag": {}, "by_entity": {}, "by_source": {}}
        for cid, cite in self.citations.items():
            if cite.url:
                self._index["by_url"][cite.url] = cid
            for tag in cite.tags:
                if tag not in self._index["by_tag"]:
                    self._index["by_tag"][tag] = []
                self._index["by_tag"][tag].append(cid)
            for entity in cite.entities:
                if entity not in self._index["by_entity"]:
                    self._index["by_entity"][entity] = []
                self._index["by_entity"][entity].append(cid)
            if cite.source_type:
                if cite.source_type not in self._index["by_source"]:
                    self._index["by_source"][cite.source_type] = []
                self._index["by_source"][cite.source_type].append(cid)
        self._save_index()

    def _save_index(self):
        with open(self.index_file, "w") as f:
            json.dump(self._index, f, indent=2)

    def add(
        self,
        title: str,
        url: str,
        summary: str = "",
        source: str = "",
        tags: list[str] | None = None,
        entities: list[str] | None = None,
        source_type: SourceType = SourceType.MANUAL,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        if url in self._index["by_url"]:
            cid = self._index["by_url"][url]
            self.update(cid, summary=summary, tags=tags, entities=entities)
            return cid
        cid = str(uuid.uuid4())[:8]
        # #40: screen the raw scraped/researched text before storage --
        # covers auto_research, the deep-research importer, and manual add,
        # since all three funnel through this one function.
        from core.injection_sentinel import scan_content
        citation = Citation(
            title=title,
            url=url,
            summary=summary,
            source=source,
            tags=tags if tags is not None else [],
            entities=entities if entities is not None else [],
            source_type=source_type.value,
            metadata=metadata if metadata is not None else {},
            content_flags=scan_content(summary),
        )
        self.citations[cid] = citation
        self.graph.add_node(cid, "citation", {"title": title, "url": url})
        self._build_index()
        self._save()
        return cid

    def update(self, cid: str, **kwargs):
        if cid in self.citations:
            cite = self.citations[cid]
            # "summary" in kwargs (not a truthiness check): clearing a
            # summary to "" must still re-scan to clear stale content_flags
            # left over from a previous, since-overwritten injected summary
            # -- a falsy check here would silently leave the old flags in
            # place after the offending text was already removed.
            if "summary" in kwargs and kwargs["summary"] is not None:
                # #40: re-scan on every summary rewrite, not just first
                # write -- add()'s own dedup-by-url path routes here
                # instead of constructing a fresh Citation, so this is the
                # only place an updated summary's content gets screened.
                from core.injection_sentinel import scan_content
                kwargs["content_flags"] = scan_content(kwargs["summary"])
            for key, value in kwargs.items():
                if hasattr(cite, key) and value is not None:
                    setattr(cite, key, value)
            self._build_index()
            self._save()

    def get(self, cid: str) -> Citation | None:
        return self.citations.get(cid)

    def delete(self, cid: str) -> bool:
        """Delete a citation and its graph connections."""
        if cid not in self.citations:
            return False

        del self.citations[cid]

        for key in list(self._index.keys()):
            if cid in self._index[key]:
                self._index[key].pop(cid, None)

        self.graph.nodes.pop(cid, None)
        self.graph.edges = [
            e for e in self.graph.edges if e.get("from") != cid and e.get("to") != cid
        ]

        self._build_index()
        self._save()

        return True

    def find_by_url(self, url: str) -> Citation | None:
        cid = self._index["by_url"].get(url)
        return self.citations.get(cid) if cid else None

    def find_by_tag(self, tag: str) -> list[Citation]:
        cids = self._index["by_tag"].get(tag, [])
        return [self.citations[cid] for cid in cids if cid in self.citations]

    def find_by_entity(self, entity: str) -> list[Citation]:
        cids = self._index["by_entity"].get(entity, [])
        return [self.citations[cid] for cid in cids if cid in self.citations]

    def find_by_source(self, source_type: SourceType) -> list[Citation]:
        cids = self._index["by_source"].get(source_type.value, [])
        return [self.citations[cid] for cid in cids if cid in self.citations]

    def link(self, cid1: str, cid2: str, relationship: str, weight: float = 1.0):
        self.graph.add_edge(cid1, cid2, relationship, weight)
        if cid1 in self.citations and cid2 in self.citations:
            self.citations[cid1].relationships.append(f"{cid2}:{relationship}")
            self.citations[cid2].relationships.append(f"{cid1}:{relationship}")
        self._save()

    def add_relationship(self, source_url: str, target_url: str, relationship: str):
        source = self.find_by_url(source_url)
        target = self.find_by_url(target_url)
        if source and target:
            self.link(
                list(self._index["by_url"].values())[
                    list(self._index["by_url"].keys()).index(source_url)
                ],
                list(self._index["by_url"].values())[
                    list(self._index["by_url"].keys()).index(target_url)
                ],
                relationship,
            )

    def search(self, query: str, limit: int = 20) -> list[tuple[str, "Citation"]]:
        """Search citations by query. Returns list of (cid, Citation) tuples."""
        # Split query into words for better matching
        query_words = [w.lower() for w in query.split() if len(w) > 2]
        results = []
        for cid, cite in self.citations.items():
            score = 0
            title_lower = cite.title.lower()
            summary_lower = cite.summary.lower()
            tags_lower = [t.lower() for t in cite.tags]

            for word in query_words:
                if word in title_lower:
                    score += 10
                if word in summary_lower:
                    score += 5
                if any(word in tag for tag in tags_lower):
                    score += 3

            if score > 0:
                results.append((score, cid, cite))
        results.sort(key=lambda x: x[0], reverse=True)
        return [(cid, cite) for _, cid, cite in results[:limit]]

    def get_related(self, cid: str, depth: int = 1) -> dict[str, Any]:
        if cid not in self.graph.nodes:
            return {}
        visited = set()
        current_layer = [cid]
        for _ in range(depth):
            next_layer = []
            for node_id in current_layer:
                if node_id in visited:
                    continue
                visited.add(node_id)
                connections = self.graph.nodes[node_id].get("connections", [])
                next_layer.extend(connections)
            current_layer = next_layer
        # Also add the final layer to visited
        for node_id in current_layer:
            if node_id not in visited:
                visited.add(node_id)
        related = {}
        for node_id in visited:
            if node_id != cid and node_id in self.citations:
                related[node_id] = self.citations[node_id]
        return related

    def import_from_deep_research(self, data: dict) -> int:
        count = 0
        sources = data.get("sources", data.get("citations", []))
        for source in sources:
            if isinstance(source, dict):
                title = source.get("title", source.get("name", "Unknown"))
                url = source.get("url", source.get("link", ""))
                if url:
                    self.add(
                        title=title,
                        url=url,
                        summary=source.get("snippet", source.get("summary", "")),
                        source=source.get("source", ""),
                        tags=source.get("topics", source.get("tags", [])),
                        entities=source.get("entities", []),
                        source_type=SourceType.GOOGLE_DEEP_RESEARCH,
                        metadata=source,
                    )
                    count += 1
        return count

    def export_json(self) -> dict:
        return {
            "citations": {k: v.to_dict() for k, v in self.citations.items()},
            "graph": {"nodes": self.graph.nodes, "edges": self.graph.edges},
            "exported_at": datetime.now(timezone.utc).isoformat(),
        }

    def import_bundle(self, citations: dict[str, dict], graph: dict | None = None) -> dict:
        """Merge an export_json() bundle back in, preserving citation IDs.

        Unlike add(), which always mints a fresh ID, this keeps the IDs from
        the bundle so that graph edges (which reference citations by ID)
        stay valid — the whole point of a "knowledge graph" export is the
        connections between citations, not just the citations themselves.
        Existing local IDs are never overwritten, so re-importing the same
        bundle twice is a no-op the second time.
        """
        citations_imported = 0
        citations_skipped = 0
        for cid, data in citations.items():
            if cid in self.citations:
                citations_skipped += 1
                continue
            try:
                citation = Citation.from_dict(dict(data))
            except TypeError:
                citations_skipped += 1
                continue
            self.citations[cid] = citation
            self.graph.add_node(cid, "citation", {"title": citation.title, "url": citation.url})
            citations_imported += 1

        edges_added = 0
        existing_edges = {
            (e.get("from"), e.get("to"), e.get("relationship")) for e in self.graph.edges
        }
        for edge in (graph or {}).get("edges", []):
            key = (edge.get("from"), edge.get("to"), edge.get("relationship"))
            if key in existing_edges:
                continue
            from_id, to_id = edge.get("from"), edge.get("to")
            if from_id in self.citations and to_id in self.citations:
                self.graph.edges.append(edge)
                existing_edges.add(key)
                if from_id in self.graph.nodes:
                    self.graph.nodes[from_id].setdefault("connections", []).append(to_id)
                if to_id in self.graph.nodes:
                    self.graph.nodes[to_id].setdefault("connections", []).append(from_id)
                edges_added += 1

        self._build_index()
        self._save()
        return {
            "citations_imported": citations_imported,
            "citations_skipped": citations_skipped,
            "edges_added": edges_added,
        }

    def _save(self):
        with open(self.citations_file, "w") as f:
            json.dump({k: v.to_dict() for k, v in self.citations.items()}, f, indent=2)
        with open(self.graph_file, "w") as f:
            json.dump(
                {"nodes": self.graph.nodes, "edges": self.graph.edges}, f, indent=2
            )

    def stats(self) -> dict:
        return {
            "total_citations": len(self.citations),
            "by_source": {k: len(v) for k, v in self._index["by_source"].items()},
            "total_tags": len(self._index["by_tag"]),
            "total_entities": len(self._index["by_entity"]),
            "total_relationships": len(self.graph.edges),
        }

    def clear(self):
        """Clear all citations, graph, and index storage files."""
        import logging

        logger = logging.getLogger("tropelex.tropebook")
        logger.info("Clearing all data...")

        self.citations = {}
        self.graph = KnowledgeGraph()
        self._index = {"by_url": {}, "by_tag": {}, "by_entity": {}, "by_source": {}}

        # Delete storage files
        for f in [self.citations_file, self.graph_file, self.index_file]:
            if f.exists():
                try:
                    f.unlink()
                    logger.info(f"Deleted {f}")
                except Exception as e:
                    logger.warning(f"Could not delete {f}: {e}")

        logger.info("Clear complete")

    def merge_duplicates(self):
        url_to_cid = {}
        duplicates = []
        for cid, cite in self.citations.items():
            if cite.url in url_to_cid:
                duplicates.append((cid, url_to_cid[cite.url]))
            else:
                url_to_cid[cite.url] = cid
        for dup_cid, orig_cid in duplicates:
            self.link(dup_cid, orig_cid, "duplicate_of")
            del self.citations[dup_cid]
        self._build_index()
        self._save()
        return len(duplicates)
