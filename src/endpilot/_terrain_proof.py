"""Track exact terrain dependencies across action and search boundaries."""

from collections import defaultdict


class TerrainProof:
    """Dependencies of a synchronous read, retained across yields.

    A route needs the exact observations it read. A swept volume can
    instead prove the same physical predicate again at each mutation.
    Loss of coverage on unload is terminal for both.
    """

    def __init__(self, world, predicate=None):
        self.world = world
        self.cells = defaultdict(set)
        self.sections = set()
        self.coverage = set()
        self.current = True
        self._predicate = predicate
        world._terrain_proofs.add(self)
        if predicate is not None:
            self.invalidate()

    def fork_reads(self):
        """Keep this read set independently invalidatable as a search branches."""
        other = self.world.terrain_proof()
        other.current = self.current
        other.sections.update(self.sections)
        other.coverage.update(self.coverage)
        for section, keys in self.cells.items():
            other.cells[section].update(keys)
        return other

    def invalidate(self):
        self.current = False
        if self._predicate is not None:
            self.cells.clear()
            self.sections.clear()
            self.coverage.clear()
            with self.world._track_navigation_terrain(self):
                self.current = self._predicate() is True

    def unload(self, invalidated):
        if (any(invalidated((x, z)) for x, _, z in self.cells.keys() | self.sections)
                or any(map(invalidated, self.coverage))):
            self.current = False

    def read(self, key):
        x, y, z, _ = key
        self.cells[x >> 4, y >> 4, z >> 4].add(key)


def section_dependencies(proofs, key, *, replacing, same, updates):
    """Group affected layer reads once before the section overlay is retired."""
    affected = defaultdict(set)
    invalid = set()
    for proof in proofs:
        if not proof.current:
            continue
        if not replacing and key in proof.sections:
            invalid.add(proof)
        else:
            for cell in proof.cells.get(key, ()):
                if not same or cell in updates:
                    affected[cell].add(proof)
    return affected, invalid
