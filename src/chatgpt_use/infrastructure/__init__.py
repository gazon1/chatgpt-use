"""The infrastructure layer: the paths, the lock, and later the receipt store."""

from .paths import Paths
from .surface_lock import SurfaceLock, holder_label

__all__ = ["Paths", "SurfaceLock", "holder_label"]
