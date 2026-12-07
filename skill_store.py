"""Manage installed skill packs and recover interrupted file operations."""

import hashlib
import json
import os
import re
import shutil
import stat
import uuid
from dataclasses import asdict, dataclass, replace
from pathlib import Path


SUPERPOWERS_SOURCE = r"E:\tools\SKILLS\superpowers\skills"
SUPERPOWERS_ID = "superpowers"


class SkillError(Exception):
    """A problem the user can resolve without changing app state by hand."""


@dataclass(frozen=True)
class Skill:
    name: str
    device: int
    inode: int
    digest: str


@dataclass(frozen=True)
class Pack:
    id: str
    name: str
    source: str
    installed: tuple[Skill, ...] | None = None

    @property
    def enabled(self):
        return self.installed is not None


@dataclass(frozen=True)
class Transaction:
    pack_id: str
    action: str
    phase: str
    stage_id: str
    stage_device: int
    stage_inode: int
    names: tuple[str, ...]
    skills: tuple[Skill, ...] = ()


@dataclass(frozen=True)
class State:
    destination: str
    packs: tuple[Pack, ...]
    transaction: Transaction | None = None


def _absolute_path(value):
    path = Path(value).expanduser()
    if not path.is_absolute() or path == Path(path.anchor):
        raise SkillError(f"Choose an absolute folder path below the drive root.\n{path}")
    resolved = path.resolve()
    if resolved == Path(resolved.anchor):
        raise SkillError(f"Choose a folder below the drive root.\n{path}")
    return resolved


def _check_overlap(destination, sources):
    for source in sources:
        if destination.is_relative_to(source) or source.is_relative_to(destination):
            raise SkillError(f"The destination and source must be separate folders.\n{destination}\n{source}")


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _directory_info(path, *, missing_ok=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing_ok:
            return None
        raise SkillError(f"Folder is unavailable.\n{path}") from None
    if _is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise SkillError(f"Expected a regular folder.\n{path}")
    return info


def _children(path):
    children = {}
    for child in path.iterdir():
        key = child.name.casefold()
        if key in children:
            raise SkillError(f"Folder contains names that differ only by case.\n{path}")
        children[key] = child
    return children


def _tree(path):
    """Yield the names and types in a tree without following reparse points."""
    for child in sorted(path.iterdir(), key=lambda item: item.name):
        info = child.lstat()
        if _is_link(info):
            raise SkillError(f"Symbolic links and junctions are unsupported in skill files.\n{child}")
        if stat.S_ISDIR(info.st_mode):
            yield child, True
            yield from _tree(child)
        elif stat.S_ISREG(info.st_mode):
            yield child, False
        else:
            raise SkillError(f"Unsupported skill file type.\n{child}")


def _fingerprint(path):
    info = _directory_info(path)
    digest = hashlib.sha256()
    for child, is_directory in _tree(path):
        relative = child.relative_to(path).as_posix().encode("utf-8", errors="surrogatepass")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(b"D" if is_directory else b"F")
        if not is_directory:
            with child.open("rb") as file:
                digest.update(hashlib.file_digest(file, "sha256").digest())
    return Skill(path.name, info.st_dev, info.st_ino, digest.hexdigest())


def _copy_tree(source, destination):
    _directory_info(source)
    destination.mkdir()
    for child, is_directory in _tree(source):
        copied = destination / child.relative_to(source)
        if is_directory:
            copied.mkdir()
        else:
            shutil.copyfile(child, copied, follow_symlinks=False)


def _matches_identity(path, device, inode):
    if path is None:
        return False
    info = path.lstat()
    return not _is_link(info) and stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) == (device, inode)


def _require_unchanged(path, skill):
    if not _matches_identity(path, skill.device, skill.inode) or _fingerprint(path) != skill:
        raise SkillError(f"Installed skill was edited or replaced.\n{path}")


def _valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) is not None


def _valid_names(names):
    return (
        all(isinstance(name, str) and name not in ("", ".", "..")
            and not any(character in name for character in '\\/:*?"<>|\0')
            and not name.endswith((" ", ".")) for name in names)
        and len({name.casefold() for name in names}) == len(names)
    )


class SkillStore:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.state_path = self.directory / "state.json"
        self.state = self._load()

    def _load(self):
        try:
            with self.state_path.open(encoding="utf-8") as file:
                data = json.load(file)
        except FileNotFoundError:
            return State(str(Path.home() / ".agents" / "skills"), (
                Pack(SUPERPOWERS_ID, "Superpowers", SUPERPOWERS_SOURCE),
            ))
        except (ValueError, OSError) as error:
            raise SkillError(f"Unable to read the saved settings.\n{self.state_path}\n{error}") from error

        try:
            if data["version"] != 1 or not Path(data["destination"]).is_absolute():
                raise ValueError("Unsupported settings format")
            packs = []
            for item in data["packs"]:
                installed = item["installed"]
                if installed is not None:
                    installed = tuple(Skill(**skill) for skill in installed)
                    if not installed or not _valid_names([skill.name for skill in installed]):
                        raise ValueError("Invalid installed skill names")
                pack = Pack(item["id"], item["name"], item["source"], installed)
                if (pack.id != SUPERPOWERS_ID and not _valid_id(pack.id)) or not Path(pack.source).is_absolute():
                    raise ValueError("Invalid pack ID or source path")
                if not isinstance(pack.name, str) or not pack.name.strip():
                    raise ValueError("Invalid pack name")
                packs.append(pack)
            if len({pack.id for pack in packs}) != len(packs):
                raise ValueError("Duplicate pack IDs")
            transaction = None
            if data["transaction"] is not None:
                item = data["transaction"]
                item["names"] = tuple(item["names"])
                item["skills"] = tuple(Skill(**skill) for skill in item["skills"])
                transaction = Transaction(**item)
                self._validate_transaction(transaction, packs)
            return State(data["destination"], tuple(packs), transaction)
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            raise SkillError(f"The saved settings are invalid.\n{self.state_path}\n{error}") from error

    @staticmethod
    def _validate_transaction(transaction, packs):
        pack = next((pack for pack in packs if pack.id == transaction.pack_id), None)
        valid_phases = {"enable": {"preparing", "moving", "discard", "committed"},
                        "disable": {"moving", "committed"}}
        if (pack is None or not _valid_id(transaction.stage_id)
                or transaction.phase not in valid_phases.get(transaction.action, set())
                or not transaction.names or not _valid_names(transaction.names)):
            raise ValueError("Invalid pending skill operation")
        if transaction.phase != "preparing" and tuple(skill.name for skill in transaction.skills) != transaction.names:
            raise ValueError("Pending skill names do not match the operation")
        expected_enabled = (transaction.action == "enable") == (transaction.phase == "committed")
        if expected_enabled != pack.enabled or (pack.enabled and pack.installed != transaction.skills):
            raise ValueError("Pending skill operation disagrees with the installed pack")

    def _save(self, state):
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8", newline="\n") as file:
            json.dump({"version": 1, **asdict(state)}, file, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, self.state_path)
        self.state = state

    def _require_idle(self):
        if self.state.transaction is not None:
            raise SkillError("Retry recovery before changing skill packs or paths.")

    def _pack(self, pack_id):
        return next(pack for pack in self.state.packs if pack.id == pack_id)

    def _with_pack(self, updated):
        return replace(self.state, packs=tuple(updated if pack.id == updated.id else pack for pack in self.state.packs))

    def _pack_name(self, name, except_id=None):
        name = name.strip()
        if not name or any(ord(character) < 32 for character in name):
            raise SkillError("Enter a pack name on a single line.")
        if any(pack.id != except_id and pack.name.casefold() == name.casefold() for pack in self.state.packs):
            raise SkillError(f"A pack named {name} already exists.")
        return name

    def add_pack(self, name, source):
        self._require_idle()
        source = _absolute_path(source)
        _check_overlap(_absolute_path(self.state.destination), [source])
        pack = Pack(uuid.uuid4().hex, self._pack_name(name), str(source))
        self._save(replace(self.state, packs=(*self.state.packs, pack)))

    def rename_pack(self, pack_id, name):
        self._require_idle()
        self._save(self._with_pack(replace(self._pack(pack_id), name=self._pack_name(name, pack_id))))

    def set_source(self, pack_id, source):
        self._require_idle()
        pack = self._pack(pack_id)
        if pack.enabled:
            raise SkillError("Switch the pack off before changing its source.")
        source = _absolute_path(source)
        _check_overlap(_absolute_path(self.state.destination), [source])
        self._save(self._with_pack(replace(pack, source=str(source))))

    def remove_pack(self, pack_id):
        self._require_idle()
        if self._pack(pack_id).enabled:
            raise SkillError("Switch the pack off before removing it.")
        self._save(replace(self.state, packs=tuple(pack for pack in self.state.packs if pack.id != pack_id)))

    def set_destination(self, destination):
        self._require_idle()
        if any(pack.enabled for pack in self.state.packs):
            raise SkillError("Switch all packs off before changing the destination.")
        destination = _absolute_path(destination)
        _check_overlap(destination, [_absolute_path(pack.source) for pack in self.state.packs])
        self._save(replace(self.state, destination=str(destination)))

    def _destination(self):
        saved = Path(self.state.destination)
        destination = _absolute_path(saved)
        if destination != saved:
            raise SkillError(f"The installed destination now resolves to a different location.\n{saved}\n{destination}")
        _directory_info(Path(destination.anchor))
        _directory_info(destination, missing_ok=True)
        return destination

    @staticmethod
    def _stage_path(destination, stage_id):
        return destination.with_name(f".skill-toggle-{stage_id}")

    def _start(self, destination, pack, action, names, skills=()):
        stage_id = uuid.uuid4().hex
        stage = self._stage_path(destination, stage_id)
        stage.mkdir()
        info = stage.lstat()
        phase = "preparing" if action == "enable" else "moving"
        transaction = Transaction(pack.id, action, phase, stage_id, info.st_dev, info.st_ino, names, skills)
        try:
            self._save(replace(self.state, transaction=transaction))
        except OSError:
            stage.rmdir()
            raise
        return stage, transaction

    def _change_phase(self, transaction, phase, *, skills=None):
        transaction = replace(transaction, phase=phase, skills=transaction.skills if skills is None else skills)
        self._save(replace(self.state, transaction=transaction))
        return transaction

    def set_enabled(self, pack_id, enabled):
        self._require_idle()
        pack = self._pack(pack_id)
        if enabled == pack.enabled:
            return
        try:
            if enabled:
                self._enable(pack)
            else:
                self._disable(pack)
        except (OSError, SkillError) as error:
            if self.state.transaction is not None:
                try:
                    self.recover()
                except (OSError, SkillError) as recovery_error:
                    raise SkillError(f"{error}\n\nRecovery needs attention.\n{recovery_error}") from error
            raise

    def _enable(self, pack):
        destination = self._destination()
        source = _absolute_path(pack.source)
        _check_overlap(destination, [source])
        _directory_info(source)
        candidates = []
        for folder in sorted(_children(source).values(), key=lambda path: path.name.casefold()):
            info = folder.lstat()
            if _is_link(info):
                raise SkillError(f"Symbolic links and junctions are unsupported in pack sources.\n{folder}")
            if not stat.S_ISDIR(info.st_mode):
                continue
            try:
                marker = (folder / "SKILL.md").lstat()
            except FileNotFoundError:
                continue
            if _is_link(marker) or not stat.S_ISREG(marker.st_mode):
                raise SkillError(f"Expected a regular SKILL.md file.\n{folder / 'SKILL.md'}")
            candidates.append(folder)
        if not candidates:
            raise SkillError(f"No skill folders containing SKILL.md were found.\n{source}")

        existing = _children(destination) if _directory_info(destination, missing_ok=True) else {}
        collisions = [folder.name for folder in candidates if folder.name.casefold() in existing]
        if collisions:
            raise SkillError("These names already exist in the destination.\n" + "\n".join(collisions))
        destination.mkdir(parents=True, exist_ok=True)
        names = tuple(folder.name for folder in candidates)
        stage, transaction = self._start(destination, pack, "enable", names)
        skills = []
        for folder in candidates:
            before = _fingerprint(folder)
            staged = stage / folder.name
            _copy_tree(folder, staged)
            copied = _fingerprint(staged)
            if before.digest != copied.digest or _fingerprint(folder) != before:
                raise SkillError(f"The source changed while it was being copied.\n{folder}")
            skills.append(copied)
        installed = tuple(skills)
        transaction = self._change_phase(transaction, "moving", skills=installed)
        for skill in installed:
            _require_unchanged(stage / skill.name, skill)
            self._move(stage / skill.name, destination)
        for skill in installed:
            _require_unchanged(destination / skill.name, skill)
        self._save(replace(self._with_pack(replace(pack, installed=installed)),
                           transaction=replace(transaction, phase="committed")))
        self.recover()

    def _disable(self, pack):
        destination = self._destination()
        children = _children(destination) if _directory_info(destination, missing_ok=True) else {}
        present = []
        problems = []
        for skill in pack.installed:
            path = children.get(skill.name.casefold())
            if path is None:
                continue
            try:
                _require_unchanged(path, skill)
            except (OSError, SkillError):
                problems.append(str(path))
            else:
                present.append((skill, path))
        if problems:
            raise SkillError("These installed skills were edited, replaced, or could not be read.\n"
                             "Restore the original files or move these folders outside the destination, then retry.\n\n"
                             + "\n".join(problems))

        if not present:
            self._save(self._with_pack(replace(pack, installed=None)))
            return

        # Keep the full manifest in the journal. Missing entries are already removed.
        stage, transaction = self._start(destination, pack, "disable",
                                         tuple(skill.name for skill in pack.installed), pack.installed)
        for skill, path in present:
            _require_unchanged(path, skill)
            self._move(path, stage)
        for skill, path in present:
            _require_unchanged(stage / path.name, skill)
        self._save(replace(self._with_pack(replace(pack, installed=None)),
                           transaction=replace(transaction, phase="committed")))
        self.recover()

    @staticmethod
    def _move(source, destination):
        if source.name.casefold() in _children(destination):
            raise SkillError(f"A folder or file already exists at this path.\n{destination / source.name}")
        source.rename(destination / source.name)

    def recover(self):
        transaction = self.state.transaction
        if transaction is None:
            return
        destination = self._destination()
        stage = self._stage_path(destination, transaction.stage_id)
        if _directory_info(stage, missing_ok=True) is not None:
            if not _matches_identity(stage, transaction.stage_device, transaction.stage_inode):
                raise SkillError(f"The staging folder was replaced.\n{stage}")
            staged = _children(stage)
            unexpected = [path for path in staged.values() if path.name not in transaction.names]
            if unexpected:
                raise SkillError(f"Unexpected files in the staging folder.\n{unexpected[0]}")
        else:
            staged = {}

        if transaction.phase == "moving":
            transaction = self._roll_back(transaction, destination, stage, staged)
        self._clean_stage(transaction, stage)
        self._save(replace(self.state, transaction=None))

    def _roll_back(self, transaction, destination, stage, staged):
        live = _children(destination) if _directory_info(destination, missing_ok=True) else {}
        rollback = []
        for skill in transaction.skills:
            key = skill.name.casefold()
            live_path = live.get(key)
            stage_path = staged.get(key)
            if stage_path is not None and not _matches_identity(stage_path, skill.device, skill.inode):
                raise SkillError(f"A staged skill was replaced.\n{stage_path}")
            if transaction.action == "enable" and _matches_identity(live_path, skill.device, skill.inode):
                _require_unchanged(live_path, skill)
                rollback.append((live_path, stage))
            if transaction.action == "disable" and stage_path is not None:
                if live_path is not None:
                    raise SkillError(f"A folder or file prevents restoring this skill.\n{live_path}")
                # Return the original folder even if it was edited during the move.
                rollback.append((stage_path, destination))
        if rollback:
            if transaction.action == "enable" and _directory_info(stage, missing_ok=True) is None:
                raise SkillError(f"The staging folder is missing.\n{stage}")
            if transaction.action == "disable" and _directory_info(destination, missing_ok=True) is None:
                raise SkillError(f"The destination folder is missing.\n{destination}")
        for source, target in rollback:
            self._move(source, target)
        if transaction.action == "enable":
            return self._change_phase(transaction, "discard")
        return transaction

    @staticmethod
    def _clean_stage(transaction, stage):
        if _directory_info(stage, missing_ok=True) is None:
            return
        if not _matches_identity(stage, transaction.stage_device, transaction.stage_inode):
            raise SkillError(f"The staging folder was replaced.\n{stage}")
        children = tuple(stage.iterdir())
        if transaction.phase == "preparing":
            for path in children:
                if path.name not in transaction.names:
                    raise SkillError(f"Unexpected files in the staging folder.\n{path}")
                _directory_info(path)
                for _ in _tree(path):
                    pass
        elif transaction.phase == "discard" or (transaction.phase == "committed" and transaction.action == "disable"):
            skills = {skill.name: skill for skill in transaction.skills}
            for path in children:
                if path.name not in skills:
                    raise SkillError(f"Unexpected files in the staging folder.\n{path}")
                _require_unchanged(path, skills[path.name])
        elif children:
            raise SkillError(f"Unexpected files in the staging folder.\n{children[0]}")
        for path in children:
            shutil.rmtree(path)
        stage.rmdir()
