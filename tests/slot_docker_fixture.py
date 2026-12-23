"""A stand-in for Docker that keeps worker containers between commands."""

import subprocess


class SlotDocker:
    """Record every command and answer the ones a slot removal uses."""

    def __init__(self, *services: str) -> None:
        self.containers = {f"id-{service}": service for service in services}
        self.commands: list[list[str]] = []
        self.stuck_volume = False

    def __call__(
        self, command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        self.commands.append(command)
        if command[1] == "ps":
            rows = "".join(f"{key} {name}\n" for key, name in self.containers.items())
            return subprocess.CompletedProcess(command, 0, stdout=rows)
        if command[1] == "rm":
            for key in command[2:]:
                del self.containers[key]
        if command[1] == "volume" and self.stuck_volume:
            return subprocess.CompletedProcess(command, 1, stderr="volume is in use")
        return subprocess.CompletedProcess(command, 0)

    @property
    def changes(self) -> list[list[str]]:
        """Every command after `docker` that changes something."""
        return [command[1:] for command in self.commands if command[1] != "ps"]


def removed_volumes(uid: int) -> list[list[str]]:
    """The volume commands of one complete slot removal."""
    project = "campo-sandbox-paperclip"
    return [
        ["volume", "rm", f"{project}_slot-{uid}-{name}"]
        for name in ("supervisor", "relay-sockets")
    ]
