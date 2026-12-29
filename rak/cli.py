"""Command line."""

import argparse
import dataclasses
import os
import sys
import time

from . import deploy, engine, model, system
from .system import Error

SETTINGS = ("repo", "branch", "domain", "port", "memory", "build_memory", "tls")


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
        elif key == "tls":
            if value not in ("true", "false"):
                raise Error("tls must be true or false")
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
        deployed = f", release {release.current}" if release.current else ", not deployed"
        changes = engine.plan(config)
        print(f"{config.name}: {config.state}{deployed}, {config.domain}, port {config.port}"
              + (f", {len(changes)} differences" if changes else ""))
        for item in changes:
            print(f"  to do: {item}")
        drifted.extend(changes)
    return each(selected(arguments), show) or (1 if drifted else 0)


def cmd_deploy(arguments):
    config = deployable(arguments.app)
    report = reporter(config)
    # Start from a sound machine, so that a later failure can only come from the new release.
    engine.apply(config, report)
    name = deploy.prepare(config, arguments.ref or config.branch, report)
    if name == model.Release.load(config).current:
        print(f"{config.name}: {name} is already deployed")
        return
    engine.switch(config, name, report)
    print(f"{config.name}: {name} deployed" + ("" if config.state == "running" else ", the app is stopped"))


def cmd_rollback(arguments):
    config = deployable(arguments.app)
    release = model.Release.load(config)
    if not release.previous:
        raise Error(f"{config.name} has no previous release")
    engine.switch(config, release.previous, reporter(config))
    print(f"{config.name}: back to {release.previous}")


def deployable(name):
    config = existing(name)
    if config.state == "removed":
        raise Error(f"{name} is being removed; run: rak apply {name}")
    return config


def reporter(config):
    return lambda change: print(f"  {config.name}: {change}", flush=True)


def cmd_key(arguments):
    print(deploy.public_key(deployable(arguments.app)))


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
    commands = root.add_subparsers(dest="command", required=True, metavar="command")

    def add(name, function, text, app="required"):
        command = commands.add_parser(name, help=text, description=text)
        command.set_defaults(function=function)
        command.add_argument("app", nargs="?" if app == "optional" else None)
        return command

    create = add("create", cmd_create, "Declare an app and prepare its account, nginx site and certificate.")
    create.add_argument("--repo", required=True)
    create.add_argument("--domain", required=True)
    create.add_argument("--branch")
    create.add_argument("--port", type=int, help="default: first free port from 3000")
    create.add_argument("--memory", help="limit for the whole app, such as 300M (default: 512M)")
    create.add_argument("--build-memory", help="limit for the build (default: 512M)")
    create.add_argument("--no-tls", dest="tls", action="store_const", const=False)
    add("set", cmd_set, "Change settings, such as: set blog memory=300M").add_argument("values", nargs="+")
    add("key", cmd_key, "Show the deploy key to add to a private repository. Created if needed.")
    add("deploy", cmd_deploy, "Fetch, build and run the last commit of the branch.").add_argument(
        "--ref", help="deploy this branch, tag or commit instead")
    add("rollback", cmd_rollback, "Go back to the previous release.")
    add("start", cmd_start, "Start an app, now and at boot.")
    add("stop", cmd_stop, "Stop an app, now and at boot.")
    add("plan", cmd_plan, "Show what apply would change.", "optional")
    add("apply", cmd_apply, "Make the server match the desired state.", "optional")
    add("status", cmd_status, "Show the apps. Exits with 1 if one differs from its desired state.", "optional")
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
        with engine.lock():
            return arguments.function(arguments) or 0
    except KeyboardInterrupt:
        print("interrupted: repeat the command to finish it", file=sys.stderr)
        return 130
    except (Error, EOFError) as error:
        print(f"error: {error or 'no confirmation given'}", file=sys.stderr)
        return 1
