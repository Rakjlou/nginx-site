"""Command line."""

import argparse
import dataclasses
import os
import sys
import time

from . import __version__, deploy, engine, model, system, upgrade
from .resources import InterruptedRun, Units, update_problem
from .system import Error, Temporary

SETTINGS = ("repo", "branch", "domain", "port", "memory", "build_memory", "max_upload", "tls", "auto_update")


def existing(name):
    config = model.load_config(name)
    if config is None:
        raise Error(f"no such app: {name}")
    return config


def apply(config):
    if not engine.apply(config, reporter(config)):
        print(f"{config.name}: nothing to change")
    else:
        print(f"{config.name}: done")


def change(config, **values):
    """Record a new desired state, then apply it."""
    if config.state == "removed":
        raise Error(f"{config.name} is being removed; run: rak apply {config.name}")
    config = dataclasses.replace(config, **values)
    engine.check_conflicts(config)
    config.save()
    apply(config)


def cmd_create(arguments):
    given = {key: getattr(arguments, key) for key in SETTINGS if getattr(arguments, key) is not None}
    config = model.load_config(arguments.app)
    if config is None:
        given.setdefault("port", engine.free_port())
        config = model.Config(name=arguments.app, **given)
        engine.check_conflicts(config)
        model.CONFIG_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
        config.save()
    else:
        # Repeating the same command resumes it. Anything else must be explicit.
        for key, value in given.items():
            if getattr(config, key) != value:
                raise Error(f"{config.name} already exists with {key} = {getattr(config, key)}; "
                            f"to change it: rak set {config.name} {key}={value}")
    apply(config)


def cmd_set(arguments):
    values = {}
    for item in arguments.values:
        key, separator, value = item.partition("=")
        if key not in SETTINGS or not separator:
            raise Error(f"expected key=value, with a key among: {', '.join(SETTINGS)}")
        if key == "port":
            if not value.isdecimal():
                raise Error("port must be a number")
            value = int(value)
        elif key in ("tls", "auto_update"):
            if value not in ("true", "false"):
                raise Error(f"{key} must be true or false")
            value = value == "true"
        values[key] = value
    change(existing(arguments.app), **values)


def cmd_start(arguments):
    change(existing(arguments.app), state="running")


def cmd_stop(arguments):
    change(existing(arguments.app), state="stopped")


def selected(arguments):
    return [existing(arguments.app)] if arguments.app else model.load_configs()


def each(configs, action):
    """Run an action on each app. A failure does not prevent the others."""
    failed = False
    for config in configs:
        try:
            action(config)
        except Error as error:
            failed = True
            print(f"error: {config.name}: {error}", file=sys.stderr)
    return 1 if failed else 0


def cmd_apply(arguments):
    return each(selected(arguments), apply)


def cmd_plan(arguments):
    def show(config):
        changes = engine.plan(config)
        for item in changes:
            print(f"  {config.name}: {item}")
        if not changes:
            print(f"{config.name}: nothing to change")
    return each(selected(arguments), show)


def cmd_status(arguments):
    """Exit with 1 when an app differs from its desired state."""
    drifted = []

    def show(config):
        release = model.Release.load(config)
        deployed = f", release {release.label(release.current)}" if release.current else ", not deployed"
        changes = engine.plan(config)
        print(f"{config.name}: {config.state}{deployed}, {config.domain}, port {config.port}"
              + (f", {len(changes)} differences" if changes else ""))
        if config.auto_update:
            followed, problem = deploy.Followed.load(config), system.read(update_problem(config))
            print("  automatic updates: waiting for a version "
                  + (f"above {followed.mark}" if followed.mark else "tag") + f" on {config.branch}")
            if followed.error:
                print(f"  last deployment failed: {followed.error}")
            if followed.outside:
                print(f"  {followed.outside} is ignored: it is not on {config.branch}")
            if problem:
                print(f"  the last search for updates failed: {problem.strip()}")
        for item in changes:
            print(f"  to do: {item}")
        drifted.extend(changes)
    return each(selected(arguments), show) or (1 if drifted else 0)


def cmd_deploy(arguments):
    config = deployable(arguments.app)
    repository = deploy.Repository(config)
    repository.fetch(reporter(config))
    if arguments.ref:
        commit = repository.commit(arguments.ref)
        tag = arguments.ref if repository.query("show-ref", "--verify", "-q", f"refs/tags/{arguments.ref}")[0] == 0 else ""
        deploy_commit(config, commit, tag)
        return
    tag = repository.followed()
    if not tag:
        raise Error(f"no version to deploy: there is no tag such as v1.0.0 on {config.branch}. "
                    f"Push one, or deploy the branch itself: rak deploy {config.name} --ref {config.branch}")
    commit = repository.commit(f"refs/tags/{tag}")
    release = model.Release.load(config)
    if (release.current and release.current not in release.versions and not commit.startswith(release.current)
            and repository.contains(release.current, commit)):
        raise Error(f"the current release {release.current} is more recent than {tag}, the highest version. "
                    f"To go back to it: rak deploy {config.name} --ref {tag}")
    deploy_commit(config, commit, tag)


def deploy_commit(config, commit, tag):
    report = reporter(config)
    try:
        # Start from a sound machine, so that a later failure can only come from the new release.
        engine.apply(config, report)
        name = deploy.prepare(config, commit, report)
        release = model.Release.load(config)
        new = name != release.current
        if new:
            engine.switch(config, name, report, tag)
        elif tag and release.versions.get(name) != tag:
            release.versions[name] = tag
            release.save(config)
    except Temporary:
        raise
    except Error as error:
        deploy.Followed.record(config, f"{tag or commit[:12]}: {first_line(error)}")
        raise
    deploy.Followed.record(config)
    label = model.Release.load(config).label(name)
    if not new:
        print(f"{config.name}: {label} is already deployed")
    else:
        print(f"{config.name}: {label} deployed" + ("" if config.state == "running" else ", the app is stopped"))


def first_line(error):
    return str(error).partition("\n")[0]


def cmd_update(arguments):
    """Deploy the new versions of the apps with auto_update. Run by a timer."""
    done = []

    def update(config):
        # The first deployment is manual: the app may still need its secrets.
        if not config.auto_update or config.state != "running" or not model.Release.load(config).current:
            return
        path, problem = update_problem(config), None
        try:
            # Most passes stop here, without the lock.
            repository, followed = deploy.Repository(config), deploy.Followed.load(config)
            seen = repository.candidates(followed.mark)
            if seen and seen != followed.seen:
                with engine.lock():
                    # A command may have changed something in the meantime: then wait for the next pass.
                    if model.load_config(config.name) == config and deploy.Followed.load(config) == followed:
                        deploy_newer(config, repository, seen)
        except engine.Busy:
            done.append(config)
            print(f"{config.name}: another rak command is running, the update waits for the next pass")
        except Temporary as error:
            problem = first_line(error) + "\n"
            raise
        finally:
            if system.read(path) != problem:
                if problem is None:
                    system.delete(path)
                else:
                    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                    system.write(path, problem, 0o600)

    def deploy_newer(config, repository, seen):
        repository.fetch(reporter(config))
        followed = deploy.Followed.load(config)  # the new tags may name what is already deployed
        tag = repository.followed()
        commit = repository.commit(f"refs/tags/{tag}") if tag else ""
        release = model.Release.load(config)
        unnamed = commit.startswith(release.current) and release.current not in release.versions
        if deploy.newer(tag, followed.mark) or unnamed:
            done.append(config)
            deploy_commit(config, commit, tag)
        else:
            followed.seen, followed.outside = seen, repository.highest()
            followed.save(config)

    code = each(model.load_configs(), update)
    if not done and not code:
        print("nothing to update")
    return code


def cmd_rollback(arguments):
    config = deployable(arguments.app)
    release = model.Release.load(config)
    if not release.previous:
        raise Error(f"{config.name} has no previous release")
    # First, so that an automatic update never undoes this, even after an interruption.
    deploy.Followed.record(config)
    engine.switch(config, release.previous, reporter(config))
    print(f"{config.name}: back to {release.label(release.previous)}")


def cmd_run(arguments):
    """Run one command like the processes of the app, with the lock held: no deployment in the meantime."""
    config = deployable(arguments.app)
    release = model.Release.load(config)
    command = arguments.command_line[1:] if arguments.command_line[:1] == ["--"] else arguments.command_line
    if not command:
        raise Error(f"no command given, such as: rak run {config.name} -- ls -l")
    if not release.current:
        raise Error(f"{config.name} has no release yet; run: rak deploy {config.name}")
    leftover = InterruptedRun(config)
    if leftover.drift():
        leftover.fix()
    properties = [f"--property={line}" for line in Units(config, release).sandbox(port=True).splitlines() if line]
    terminal = "--pty" if sys.stdin.isatty() and sys.stdout.isatty() else "--pipe"
    try:
        # The shell finds the command from the directory of the release. systemd would replace a single "$".
        return system.attached("systemd-run", "--quiet", "--collect", "--wait", terminal, "--service-type=exec",
                               f"--unit={leftover.unit}", *properties, "--", "/bin/sh", "-c", 'exec "$$@"', "sh",
                               *(word.replace("$", "$$") for word in command))
    finally:
        # Ctrl-C only stops systemd-run.
        if leftover.drift():
            leftover.fix()


def deployable(name):
    config = existing(name)
    if config.state == "removed":
        raise Error(f"{name} is being removed; run: rak apply {name}")
    return config


def reporter(config):
    return lambda change: print(f"  {config.name}: {change}", flush=True)


def cmd_key(arguments):
    print(deploy.public_key(deployable(arguments.app)))


def cmd_upgrade(arguments):
    if arguments.back:
        upgrade.back()
    else:
        upgrade.upgrade()


def cmd_remove(arguments):
    config = model.load_config(arguments.app)
    if config is None:
        print(f"{arguments.app}: no such app, nothing to remove")
        return
    if config.state != "removed":
        fate = "and its data are deleted" if arguments.purge else "is deleted, its data and secrets are archived"
        if not arguments.yes and input(f"{config.name} {fate}. Type its name to confirm: ") != config.name:
            raise Error("cancelled")
        config = dataclasses.replace(config, state="removed", purge=arguments.purge,
                                     archive=f"{config.name}-{time.strftime('%Y%m%d-%H%M%S')}")
        config.save()
    apply(config)


def parser():
    root = argparse.ArgumentParser(prog="rak", description="Manage the services of this server.")
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="command", required=True, metavar="command")

    def add(name, function, text, app="required"):
        command = commands.add_parser(name, help=text, description=text)
        command.set_defaults(function=function)
        if app != "none":
            command.add_argument("app", nargs="?" if app == "optional" else None)
        return command

    create = add("create", cmd_create, "Declare an app and prepare its account, nginx site and certificate.")
    create.add_argument("--repo", required=True)
    create.add_argument("--domain", required=True)
    create.add_argument("--branch")
    create.add_argument("--port", type=int, help="default: first free port from 3000")
    create.add_argument("--memory", help="limit for the whole app, such as 300M (default: 512M)")
    create.add_argument("--build-memory", help="limit for the build (default: 512M)")
    create.add_argument("--max-upload", help="largest request accepted by nginx (default: 100M)")
    create.add_argument("--no-tls", dest="tls", action="store_const", const=False)
    create.add_argument("--auto-update", action="store_const", const=True,
                        help="after the first deployment, deploy each new version tag of the branch")
    add("set", cmd_set, "Change settings, such as: set blog memory=300M").add_argument("values", nargs="+")
    add("key", cmd_key, "Show the deploy key to add to a private repository. Created if needed.")
    add("deploy", cmd_deploy, "Fetch, build and run the highest version tag of the branch, such as v1.2.0.").add_argument(
        "--ref", help="deploy this branch, tag or commit instead")
    add("rollback", cmd_rollback, "Go back to the previous release.")
    add("update", cmd_update, "Deploy the new versions of the apps with auto_update. Runs every two minutes.", "none")
    add("run", cmd_run, "Run one command as the app, with its secrets and data: run blog -- ./bin/import").add_argument(
        "command_line", nargs=argparse.REMAINDER, metavar="command")
    add("start", cmd_start, "Start an app, now and at boot.")
    add("stop", cmd_stop, "Stop an app, now and at boot.")
    add("plan", cmd_plan, "Show what apply would change.", "optional")
    add("apply", cmd_apply, "Make the server match the desired state.", "optional")
    add("status", cmd_status, "Show the apps. Exits with 1 if one differs from its desired state.", "optional")
    add("upgrade", cmd_upgrade, "Replace rak itself by its last published version.", "none").add_argument(
        "--back", action="store_true", help="return to the version before")
    remove = add("remove", cmd_remove, "Remove an app and archive its data and secrets.")
    remove.add_argument("--purge", action="store_true", help="also delete the data and secrets")
    remove.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    return root


def main(argv=None):
    arguments = parser().parse_args(argv)
    if os.geteuid() != 0:
        print("error: run this command as root", file=sys.stderr)
        return 1
    try:
        if arguments.command in ("plan", "status"):
            if engine.busy():
                print("another rak command is running: some differences may be temporary")
            return arguments.function(arguments) or 0
        if arguments.command in ("update", "upgrade"):  # they take the lock only when they change something
            return arguments.function(arguments)
        with engine.lock():
            return arguments.function(arguments) or 0
    except KeyboardInterrupt:
        print("interrupted: repeat the command to finish it", file=sys.stderr)
        return 130
    except (Error, EOFError) as error:
        print(f"error: {error or 'no confirmation given'}", file=sys.stderr)
        return 1
