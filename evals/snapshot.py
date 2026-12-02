"""GitHub Contents-shaped reader for immutable eval fixtures."""

import hashlib


def snapshot_reader(files):
    directories = {"": {}}
    for path, content in files.items():
        parent = ""
        parts = path.split("/")
        for i, name in enumerate(parts):
            child = f"{parent}/{name}" if parent else name
            entry = {"path": child, "name": name}
            if i == len(parts) - 1:
                data = content.encode()
                entry.update(
                    type="file",
                    size=len(data),
                    sha=hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest(),
                )
            else:
                entry["type"] = "dir"
                directories.setdefault(child, {})
            directories[parent][name] = entry
            parent = child

    async def fetch(path):
        if path in directories:
            return list(directories[path].values())
        return files[path]

    return fetch
