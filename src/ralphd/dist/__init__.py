"""The v1.0 distributed-run foundation: controller, workers, launcher and catalogue.

Nothing outside ralphd.dist and ralphd.testing.distfake imports this package, and it imports nothing
from ralphd.engine, ralphd.cli, ralphd.harness or ralphd.testing; websockets is its only third-party
dependency. See docs/distributed.md."""
