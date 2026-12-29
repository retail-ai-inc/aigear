"""Resolve only fixed objects. Local absolute paths never enter a plan."""

from .lineage import members
from .asset_errors import InvalidArtifact, SnapshotConflict, SnapshotNotFound
from .manifest import ObjectVersion, ReleaseFile
from .release_plan import Candidate, Origin


def overlap(a, b):
    a, b = a.casefold() + "/", b.casefold() + "/"
    return a.startswith(b) or b.startswith(a)


class Sources:
    def __init__(self, manager):
        self.manager = manager
        self.assets = manager.assets
        self.clients = {}

    def client(self, name):
        if name != self.assets.bucket_name:
            raise SnapshotConflict("Source outside training bucket")
        return self.assets._bucket

    def managed(self, snapshot_id, primary, extras):
        a = self.assets
        if snapshot_id:
            from .registration import Registration

            matches = [item for item in a._logical_snapshots() if item[1].run_id == snapshot_id]
            if len(matches) != 1:
                raise SnapshotNotFound("Snapshot unavailable")
            meta, m, pending = matches[0]
            if pending or not m.committed or not m.sealed or m.location != "assets":
                raise SnapshotConflict("Unavailable snapshot")
            Registration(a, snapshot_id).load(m)
            prefix = meta.name.rsplit("/", 1)[0]
            version = meta.generation
            from .release_plan import Root
            self.root = Root(version=m.pipeline_version, asset_id=m.run_id, generation=version)
            candidates = {}
            for owner, generation, directory, name, record, primary_allowed in members(a._bucket, meta, m):
                for output in record.outputs:
                    key = (owner.pipeline_version, owner.run_id, output.path)
                    candidates[key] = (name, record, output, directory, generation, primary_allowed)
            chosen = []
            if primary is not None:
                chosen = [key for key, value in candidates.items() if value[-1] and key[2].startswith(primary + "/")]
                if not chosen:
                    raise InvalidArtifact("Missing primary model")
            for extra in extras:
                matches = [key for key in candidates if (key == (extra["version"], extra["asset_id"], extra["path"])
                           if isinstance(extra, dict) else key[2] == extra)]
                if len(matches) != 1:
                    raise InvalidArtifact("Missing or ambiguous extra member")
                if matches[0] not in chosen:
                    chosen.append(matches[0])
            for identity in chosen:
                name, record, output, directory, generation, _ = candidates[identity]
                key = directory + "/" + output.path
                from .asset_operations import verify_object
                verify_object(a._bucket, key, output)
                dest = output.path.rsplit("/", 1)[-1]
                producer = ReleaseFile(path=dest, size=output.size, crc32c=output.crc32c,
                    generation=output.generation, source_path=output.path,
                    source_object=ObjectVersion(key=key, generation=output.generation),
                    step_name=name, inputs=record.inputs, producer_run_id=record.producer_run_id,
                    producer_step_revision=record.producer_step_revision)
                yield Candidate(path=dest, size=output.size, crc32c=output.crc32c,
                    source=Origin(kind="snapshot", version=identity[0], snapshot_id=identity[1],
                                  bucket=a.bucket_name, key=key, generation=output.generation,
                                  manifest_generation=generation, producer=producer.model_dump_json()))
            return
        raise SnapshotNotFound("Snapshot required")
