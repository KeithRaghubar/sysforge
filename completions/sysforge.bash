# bash completion for sysforge
#
# shellcheck shell=bash
# shellcheck disable=SC2207
# No shebang (this file is sourced, never executed), so the shell is declared
# above. SC2207 is disabled file-wide: `COMPREPLY=( $(compgen …) )` is the
# documented bash-completion idiom, and the suggested mapfile/read -a
# alternatives do not preserve compgen's word splitting on the candidates.
#
# Mirrors completions/_sysforge (zsh). Source of truth for the CLI surface is
# sysforge/verbs/registry.py build_parser() plus each verb's add_parser.
#
# Installed by PKGBUILD to /usr/share/bash-completion/completions/sysforge.
# Requires the `bash-completion` package (declared as an optdep).

_sysforge() {
    local cur prev words cword
    if declare -F _init_completion >/dev/null; then
        _init_completion -n : 2>/dev/null
    else
        cur="${COMP_WORDS[COMP_CWORD]}"
        prev="${COMP_WORDS[COMP_CWORD-1]}"
        words=("${COMP_WORDS[@]}")
        cword=$COMP_CWORD
    fi

    # Ordered by usage tier to mirror `sysforge --help` (2.5.0-F1):
    # Everyday, then Inspect, then Maintain.
    local commands="build update repair fetch search help doctor resolve env log state graphics extras bench artifact setup config packages run revert-to-stock uninstall self-uninstall"

    # Locate the top-level verb (first non-flag arg after `sysforge`) and an
    # optional subverb (first non-flag arg after the verb).
    local verb="" subverb=""
    local i
    for ((i=1; i<cword; i++)); do
        local w="${words[i]}"
        case "$w" in
            -*) ;;
            *)
                if [[ -z $verb ]]; then
                    verb="$w"
                elif [[ -z $subverb ]]; then
                    subverb="$w"
                fi
                ;;
        esac
    done

    if [[ $prev == "--color" ]]; then
        COMPREPLY=( $(compgen -W "auto always never" -- "$cur") )
        return 0
    fi

    if [[ $prev == "--thaw" ]]; then
        COMPREPLY=()
        return 0
    fi

    if [[ -z $verb ]]; then
        if [[ $cur == -* ]]; then
            COMPREPLY=( $(compgen -W "-h --help -v --verbose --quiet --py-profile --py-profile-out --timings --color --unattended --no-unattended --no-throttle --turbo --inhibit-sleep --no-inhibit-sleep --frozen --no-frozen --thaw" -- "$cur") )
        else
            COMPREPLY=( $(compgen -W "$commands" -- "$cur") )
        fi
        return 0
    fi

    case "$verb" in
        artifact)    _sysforge_artifact    ;;
        build)       _sysforge_build       ;;
        fetch)       _sysforge_fetch       ;;
        update)      _sysforge_update      ;;
        resolve)     _sysforge_resolve     ;;
        doctor)      _sysforge_doctor      ;;
        packages)    _sysforge_packages    ;;
        state)       _sysforge_state       ;;
        graphics)    _sysforge_graphics    ;;
        extras)      _sysforge_extras      ;;
        repair)      _sysforge_repair      ;;
        bench)       _sysforge_bench       ;;
        revert-to-stock) _sysforge_revert  ;;
        run)         _sysforge_run         ;;
        search)      _sysforge_search      ;;
        setup)       _sysforge_setup       ;;
        uninstall)   _sysforge_uninstall   ;;
        self-uninstall) _sysforge_self_uninstall ;;
        env)         _sysforge_env         ;;
        log)         _sysforge_log         ;;
        help)        _sysforge_help        ;;
        config)      _sysforge_config      ;;
        completions) _sysforge_completions ;;
    esac

    # argparse auto-adds -h/--help to every parser, so the flag is valid at
    # every level. Appended once here (2.5.0-F2) rather than in each verb's
    # flag list; no verb defines its own -h, so this can't duplicate.
    if [[ $cur == -* ]]; then
        COMPREPLY+=( $(compgen -W "-h --help" -- "$cur") )
    fi
}

# Match a flag-with-value pair (e.g. `--profile-conf <TAB>`) on $prev and
# complete its argument. Returns 0 if handled.
_sysforge_flag_arg() {
    case "$prev" in
        --profile-conf|--packages|--pacman-conf)
            _filedir
            return 0
            ;;
        --state-dir|--log-dir|--config-dir)
            _filedir -d
            return 0
            ;;
        -m|--makepkg|--reason|--cc|--cxx)
            return 0
            ;;
        --ld)
            COMPREPLY=( $(compgen -W "lld mold ld bfd" -- "$cur") )
            return 0
            ;;
        --class)
            COMPREPLY=( $(compgen -W "script systemd-unit pacman-hook" -- "$cur") )
            return 0
            ;;
        --start-from)
            COMPREPLY=( $(compgen -W "reconfigure toolchain packages kernel" -- "$cur") )
            return 0
            ;;
        --toolchain)
            # `build`/`run kernel` take a value; `doctor system --toolchain` is a switch.
            if [[ " ${words[*]} " != *" doctor "* ]]; then
                COMPREPLY=( $(compgen -W "gcc llvm" -- "$cur") )
                return 0
            fi
            ;;
        --verb)
            # sysforge log: every verb_log_names() entry (test_log_cmd checks).
            COMPREPLY=( $(compgen -W "build config-clean config-merge config-reset doctor fetch graphics-revert-to-stock repair revert-to-stock run-hardware run-kernel run-packages run-reconfigure run-toolchain setup state-forget state-repair uninstall update" -- "$cur") )
            return 0
            ;;
        --bootloader)
            COMPREPLY=( $(compgen -W "systemd-boot grub none" -- "$cur") )
            return 0
            ;;
        --rebuild-soname-consumers)
            COMPREPLY=( $(compgen -W "prompt auto off" -- "$cur") )
            return 0
            ;;
        --base-config)
            # A keyword or a path to a .config file.
            _filedir
            COMPREPLY+=( $(compgen -W "pkgbuild running" -- "$cur") )
            return 0
            ;;
        --base-config-merge)
            COMPREPLY=( $(compgen -W "replace overlay" -- "$cur") )
            return 0
            ;;
        --source)
            COMPREPLY=( $(compgen -W "repo aur local" -- "$cur") )
            return 0
            ;;
        --pgo)
            COMPREPLY=( $(compgen -W "record use" -- "$cur") )
            return 0
            ;;
        --autofdo)
            COMPREPLY=( $(compgen -W "record capture use" -- "$cur") )
            return 0
            ;;
    esac
    return 1
}

_sysforge_pkg_names() {
    local pkgs
    if [[ -z $cur ]]; then
        pkgs=$(sysforge completions local 2>/dev/null)
    else
        # sysforge filters and caps the ~140k-name universe itself (3.5.0-B124).
        pkgs=$(sysforge completions packages --prefix="$cur" --limit=201 2>/dev/null)
    fi
    COMPREPLY=( $(compgen -W "$pkgs" -- "$cur") )
}

_sysforge_local_pkg_names() {
    local pkgs
    pkgs=$(sysforge completions local 2>/dev/null)
    COMPREPLY=( $(compgen -W "$pkgs" -- "$cur") )
}

_sysforge_state_names() {
    local pkgs
    pkgs=$(sysforge completions state 2>/dev/null)
    COMPREPLY=( $(compgen -W "$pkgs" -- "$cur") )
}

_sysforge_manifest_names() {
    local pkgs
    pkgs=$(sysforge completions manifest 2>/dev/null)
    COMPREPLY=( $(compgen -W "$pkgs" -- "$cur") )
}

_sysforge_installed_pkg_names() {
    local pkgs
    pkgs=$(pacman -Qq 2>/dev/null)
    COMPREPLY=( $(compgen -W "$pkgs" -- "$cur") )
}

_sysforge_build() {
    _sysforge_flag_arg && return
    local flags="-m --makepkg --interactive --failed --profile-conf \
        --toolchain --save-toolchain --reset-toolchain --cc --cxx --ld \
        --no-pkg-log --log-dir --persist-log --no-persist-log --cache-report --no-cache-report --abi-check --no-abi-check \
        --no-update --cleansrc --cleansrc-force --llvm-preflight --no-llvm-preflight \
        --sandbox --no-sandbox --snapshot --no-snapshot \
        --review --no-review --force --rebuild --pgo --state-dir"
    if [[ $cur == -* ]]; then
        COMPREPLY=( $(compgen -W "$flags" -- "$cur") )
    else
        _sysforge_pkg_names || _filedir
    fi
}

_sysforge_fetch() {
    _sysforge_flag_arg && return
    local flags="--no-update --cleansrc --cleansrc-force --llvm-preflight --no-llvm-preflight --profile-conf"
    if [[ $cur == -* ]]; then
        COMPREPLY=( $(compgen -W "$flags" -- "$cur") )
    else
        _sysforge_pkg_names
    fi
}

_sysforge_update() {
    _sysforge_flag_arg && return
    local flags="--packages --dry-run --json --devel --offline --install-only --interactive \
        --no-cleanbuild --cleansrc --cleansrc-force --llvm-preflight --no-llvm-preflight \
        --sandbox --no-sandbox --snapshot --no-snapshot \
        --review --no-review --yes --sysupgrade --no-sysupgrade \
        --no-sysupgrade-report \
        --no-toolchain-preflight --include-stage-owned \
        --versions --explain-drift --rebuild-on-toolchain-drift --no-rebuild-on-toolchain-drift --rebuild-on-flag-drift --no-rebuild-on-flag-drift --rebuild-on-drift --no-rebuild-on-drift \
        -m --makepkg --state-dir --profile-conf --cache-report --no-cache-report \
        --no-pkg-log --persist-log --no-persist-log --log-dir"
    if [[ $cur == -* ]]; then
        COMPREPLY=( $(compgen -W "$flags" -- "$cur") )
    else
        _sysforge_state_names
    fi
}

_sysforge_resolve() {
    _sysforge_flag_arg && return
    local flags="--show-flags --deps --profile-conf"
    if [[ $cur == -* ]]; then
        COMPREPLY=( $(compgen -W "$flags" -- "$cur") )
    else
        _sysforge_local_pkg_names
    fi
}

_sysforge_log() {
    _sysforge_flag_arg && return
    if [[ $cur == -* ]]; then
        COMPREPLY=( $(compgen -W "--verb --log-dir --state-dir --no-pager" -- "$cur") )
    elif [[ " ${words[*]} " != *" --verb "* ]]; then
        _sysforge_local_pkg_names
    fi
}

_sysforge_doctor() {
    _sysforge_flag_arg && return
    if [[ -z $subverb ]]; then
        COMPREPLY=( $(compgen -W "system pkg" -- "$cur") )
        return
    fi
    case "$subverb" in
        system)
            local sys_flags="--distro --graphics --gfxperf --hardware --toolchain \
                --rust --cache --pacman --state --config --boot --restart --storage \
                --services --audio --network --integrity --findings-only --json"
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "$sys_flags" -- "$cur") )
            ;;
        pkg)
            local pkg_flags="--abi --rust --integrity --all --repo --graphics \
                --shallow --deep --findings-only -s --suggest --apply --no-queue --yes --dry-run --json"
            if [[ $cur == -* ]]; then
                COMPREPLY=( $(compgen -W "$pkg_flags" -- "$cur") )
            else
                _sysforge_installed_pkg_names
            fi
            ;;
    esac
}

_sysforge_artifact() {
    _sysforge_flag_arg && return
    if [[ -z $subverb ]]; then
        COMPREPLY=( $(compgen -W "list review adopt unadopt edit diff deploy remove" -- "$cur") )
        return
    fi
    case "$subverb" in
        list)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--unmanaged" -- "$cur") )
            ;;
        adopt)
            if [[ $cur == -* ]]; then
                COMPREPLY=( $(compgen -W "--class" -- "$cur") )
            else
                _filedir
            fi
            ;;
        review)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--all --include-unknown" -- "$cur") )
            ;;
        unadopt)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--force" -- "$cur") )
            ;;
        edit|diff)
            ;;
        deploy)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--all --force --adopt-live" -- "$cur") )
            ;;
        remove)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--purge --force" -- "$cur") )
            ;;
    esac
}

_sysforge_packages() {
    _sysforge_flag_arg && return
    if [[ -z $subverb ]]; then
        COMPREPLY=( $(compgen -W "list add add-group remove" -- "$cur") )
        return
    fi
    case "$subverb" in
        list)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--packages --orphans" -- "$cur") )
            ;;
        add)
            if [[ $cur == -* ]]; then
                COMPREPLY=( $(compgen -W "--packages --source --enable-build-from-source --no-cache --reason" -- "$cur") )
            else
                _sysforge_pkg_names
            fi
            ;;
        add-group)
            if [[ $cur == -* ]]; then
                COMPREPLY=( $(compgen -W "--packages" -- "$cur") )
            else
                COMPREPLY=( $(compgen -W "gnome kde xfce mate cinnamon lxqt budgie cosmic" -- "$cur") )
            fi
            ;;
        remove)
            if [[ $cur == -* ]]; then
                COMPREPLY=( $(compgen -W "--packages" -- "$cur") )
            else
                _sysforge_manifest_names
            fi
            ;;
    esac
}

_sysforge_bench() {
    _sysforge_flag_arg && return
    if [[ -z $subverb ]]; then
        COMPREPLY=( $(compgen -W "toolchain package" -- "$cur") )
        return
    fi
    case "$subverb" in
        package)
            [[ $prev == "--runs" ]] && { COMPREPLY=(); return; }
            [[ $prev == "--state-dir" ]] && { COMPREPLY=( $(compgen -d -- "$cur") ); return; }
            if [[ $cur == -* ]]; then
                COMPREPLY=( $(compgen -W "--runs --offline --state-dir" -- "$cur") )
            else
                _sysforge_local_pkg_names
            fi
            ;;
        toolchain)
            [[ $prev == "--runs" ]] && { COMPREPLY=(); return; }
            [[ $prev == "--state-dir" ]] && { COMPREPLY=( $(compgen -d -- "$cur") ); return; }
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--runs --offline --state-dir" -- "$cur") )
            ;;
    esac
}

_sysforge_graphics() {
    _sysforge_flag_arg && return
    if [[ -z $subverb ]]; then
        COMPREPLY=( $(compgen -W "list check drivers revert-to-stock" -- "$cur") )
        return
    fi
    case "$subverb" in
        list)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--source-built --json --state-dir" -- "$cur") )
            ;;
        check)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--perf --findings-only --no-queue --json" -- "$cur") )
            ;;
        drivers)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--json --state-dir" -- "$cur") )
            ;;
        revert-to-stock)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--yes --dry-run --state-dir" -- "$cur") )
            ;;
    esac
}

_sysforge_repair() {
    _sysforge_flag_arg && return
    if [[ $cur == -* ]]; then
        COMPREPLY=( $(compgen -W "--yes --dry-run --prepare --no-update --review --no-review --state-dir --log-dir" -- "$cur") )
    else
        COMPREPLY=( $(compgen -W "$(pacman -Qq 2>/dev/null)" -- "$cur") )
    fi
}

_sysforge_extras() {
    if [[ $cur == -* ]]; then
        COMPREPLY=( $(compgen -W "--json" -- "$cur") )
    elif [[ -z $subverb ]]; then
        COMPREPLY=( $(compgen -W "graphics desktop toolchain kernel" -- "$cur") )
    fi
}

_sysforge_state() {
    _sysforge_flag_arg && return
    if [[ -z $subverb ]]; then
        COMPREPLY=( $(compgen -W "list repair orphans profiles boot-entries failed forget" -- "$cur") )
        return
    fi
    case "$subverb" in
        list)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--state-dir --no-pager --json" -- "$cur") )
            ;;
        orphans)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--delete --yes --no-pager" -- "$cur") )
            ;;
        profiles)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--delete --yes --no-pager --state-dir" -- "$cur") )
            ;;
        boot-entries)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--no-pager" -- "$cur") )
            ;;
        repair)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--state-dir --dry-run" -- "$cur") )
            ;;
        failed)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--state-dir --no-pager --names --clear --clear-all" -- "$cur") )
            ;;
        forget)
            if [[ $cur == -* ]]; then
                COMPREPLY=( $(compgen -W "--state-dir" -- "$cur") )
            else
                _sysforge_state_names
            fi
            ;;
    esac
}

_sysforge_revert() {
    if [[ $cur == -* ]]; then
        COMPREPLY=( $(compgen -W "--yes --state-dir --dry-run" -- "$cur") )
    else
        _sysforge_pkg_names
    fi
}

_sysforge_search() {
    _sysforge_pkg_names
}

_sysforge_uninstall() {
    if [[ $cur == -* ]]; then
        COMPREPLY=( $(compgen -W "--yes --state-dir" -- "$cur") )
    else
        _sysforge_installed_pkg_names
    fi
}

_sysforge_self_uninstall() {
    _sysforge_flag_arg && return
    [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--keep-data --dry-run --yes --state-dir" -- "$cur") )
}

_sysforge_run() {
    _sysforge_flag_arg && return
    if [[ -z $subverb ]]; then
        COMPREPLY=( $(compgen -W "pipeline hardware reconfigure toolchain packages kernel" -- "$cur") )
        return
    fi
    case "$subverb" in
        pipeline)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "\
                --resume --start-from --retry-failed --dry-run --packages \
                --state-dir --profile-conf --no-unified-log --no-pkg-log \
                --log-dir --truncate-log --persist-log --no-persist-log --cache-report --no-cache-report --abi-check --no-abi-check \
                --no-update" -- "$cur") )
            ;;
        hardware)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--dry-run --state-dir" -- "$cur") )
            ;;
        reconfigure)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--dry-run --packages --state-dir" -- "$cur") )
            ;;
        toolchain)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "\
                --dry-run --no-update -m --makepkg --persist-log --no-persist-log --cache-report --no-cache-report \
                --abi-check --no-abi-check --state-dir --rebuild-profdata --reuse-built --no-reuse-built \
                --bolt --no-bolt --docs --no-docs --bench --no-bench --bolt-only --install-only --yes \
                --allow-dirty-llvm --allow-version-skew --allow-low-build-space \
                --rebuild-soname-consumers --cleansrc --cleansrc-force" -- "$cur") )
            ;;
        packages)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "\
                --packages --dry-run --retry-failed --no-update --no-pkg-log \
                --persist-log --no-persist-log --log-dir --cache-report --no-cache-report --abi-check --no-abi-check --state-dir \
                --profile-conf" -- "$cur") )
            ;;
        kernel)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "\
                --dry-run --no-update --cleansrc --cleansrc-force \
                --no-review-config --toolchain --bootloader --base-config \
                --base-config-merge \
                --allow-no-fallback --allow-boot-audit-failure \
                --headers --no-headers --docs --no-docs \
                --keep-hotplug-drivers --no-keep-hotplug-drivers \
                --autofdo --propeller --no-pkg-log \
                --persist-log --no-persist-log --log-dir --cache-report --no-cache-report --abi-check --no-abi-check \
                --state-dir --profile-conf" -- "$cur") )
            ;;
    esac
}

_sysforge_setup() {
    _sysforge_flag_arg && return
    if [[ $prev == --preset ]]; then
        COMPREPLY=( $(compgen -W "defaults performance low-friction secure" -- "$cur") )
        return
    fi
    [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--pacman-conf --preset" -- "$cur") )
}

_sysforge_env() {
    :
}

# `sysforge help [COMMAND [SUBCOMMAND]]`: first word is any verb, second is
# that verb's subcommand when it has one (2.5.0-F2).
_sysforge_help() {
    if [[ -z $subverb ]]; then
        COMPREPLY=( $(compgen -W "$commands" -- "$cur") )
        return
    fi
    local subs=""
    case "$subverb" in
        artifact) subs="list review adopt unadopt edit diff deploy remove" ;;
        config)   subs="merge" ;;
        doctor)   subs="system pkg" ;;
        packages) subs="list add add-group remove" ;;
        run)      subs="pipeline hardware reconfigure toolchain packages kernel" ;;
        state)    subs="list repair orphans profiles boot-entries failed forget" ;;
        graphics) subs="list check drivers revert-to-stock" ;;
        bench)    subs="toolchain package" ;;
    esac
    COMPREPLY=( $(compgen -W "$subs" -- "$cur") )
}

_sysforge_config() {
    _sysforge_flag_arg && return
    if [[ -z $subverb ]]; then
        COMPREPLY=( $(compgen -W "check clean reset merge" -- "$cur") )
        return
    fi
    case "$subverb" in
        check)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--config-dir --json" -- "$cur") )
            ;;
        clean)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--config-dir --unknown --dry-run --yes" -- "$cur") )
            ;;
        reset)
            if [[ $cur == -* ]]; then
                COMPREPLY=( $(compgen -W "--config-dir --dry-run --yes" -- "$cur") )
            else
                COMPREPLY=( $(compgen -W "sysforge.toml profiles.toml packages.toml kernel.toml toolchain.toml" -- "$cur") )
            fi
            ;;
        merge)
            [[ $cur == -* ]] && COMPREPLY=( $(compgen -W "--config-dir --dry-run --no-pager" -- "$cur") )
            ;;
    esac
}

# Internal scaffolding subcommand consumed by this completion script itself
# (and the zsh equivalent). Hidden from `sysforge --help` (argparse.SUPPRESS)
# but exposed here so `sysforge completions <TAB>` completes the resource arg.
_sysforge_completions() {
    if [[ -z $subverb ]]; then
        COMPREPLY=( $(compgen -W "packages manifest local state makepkg-flags" -- "$cur") )
    fi
}

complete -F _sysforge sysforge
