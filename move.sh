#!/usr/bin/env bash
# Moves a hermes-family to this machine, or rebuilds it here, from a backup:
#
#   bash <(curl -fsSL https://raw.githubusercontent.com/freckles4680/hermes-family/main/move.sh)
#
# It asks which backup, which directory, and whether it stays one Hermes that the family shares or becomes a separate
# one for each person. Then it gets the code and runs `./family restore` or `./accounts restore`, which starts
# everything with Signal and Routines on hold and ends with a checklist. Only restore a backup you made yourself: its
# content runs on this machine.
#
# Without questions:  move.sh --from FILE --to DIRECTORY --yes   (FILE can be user@machine:/path/to/file)
# --separate makes separate accounts of a shared Hermes, and --shared keeps it one. (--hub and --give go with
# --separate: see `./accounts restore --help`.) --docker-storage keeps the data in Docker's own storage instead of in
# the directory.
set -eu

REPO=${HERMES_FAMILY_REPO:-https://github.com/freckles4680/hermes-family}
URL=https://raw.githubusercontent.com/freckles4680/hermes-family/main/move.sh

say() { printf '%s\n' "$*"; }
die() { printf '\nerror: %s\n' "$*" >&2; exit 1; }

ask() { # question, default -> $answer
	[ -z "$yes" ] || die "'$1' has no answer: add --from and --to, or leave out --yes"
	{ printf '%s' "$1${2:+ [$2]}: " && IFS= read -r answer; } </dev/tty 2>/dev/null >/dev/tty ||
		die "this needs a terminal to ask questions in. Over SSH use \`ssh -t\`, or give --from, --to and --yes."
	answer=${answer:-${2:-}}
}

# Runs with sh here and, over SSH, on the old machine. Prints one line per backup in or just below the given
# folders: time stamp|size|path|what it is. A label comes from the backup itself, so only plain text is let through.
LIST='
PATH=$PATH:/usr/local/bin
for dir; do
	[ -d "$dir" ] || continue
	find "$dir/" -maxdepth 3 \( -name "hermes-family-*.tar" -o -name "hermes-accounts-*.tar" -o -name "hermes-data-*.tar.gz" \) -type f 2>/dev/null
done | sort -u | while IFS= read -r file; do
	stamp=$(printf %s "$file" | sed -nE "s/.*-([0-9]{8}-[0-9]{6})\.tar(\.gz)?$/\1/p")
	[ -n "$stamp" ] || continue
	size=$(wc -c 2>/dev/null <"$file") || { echo "$stamp|0|$file|not readable for $(id -un)"; continue; }
	case $file in
	*.gz) label="older: also needs .env and family.toml" ;;
	*)
		info=$(head -c 65536 "$file" | tar -xOf - manifest.json 2>/dev/null)
		get() { printf "%s\n" "$info" | sed -nE "s/^ \"$1\": \"?([A-Za-z0-9 ,._()-]{1,160})\"?,?$/\1/p"; }
		[ -n "$(get summary)" ] || continue
		label="complete: $(get summary), from $(get made_on)"
		case $(get final) in true*) label="$label (FINAL)" ;; esac ;;
	esac
	echo "$stamp|$((size))|$file|$label"
done'

# The shared Hermes and the separate accounts on a machine, as family or accounts|folder|... What is live comes first, then
# what is on hold, such as a trial copy beside it, then what is off.
FOUND='
list() { docker ps $1 --filter "label=$2" --format "$3|{{.Label \"com.docker.compose.project.working_dir\"}}|{{.Label \"com.docker.compose.service\"}}|{{.Label \"com.docker.compose.project.config_files\"}}" 2>/dev/null | grep "|gateway|"; }
both() { list "$1" com.docker.compose.project=hermes-family family; list "$1" hermes.setup accounts; }
on() { both "" | grep -v compose.hold; both ""; }
folder() { { on; both -a; } | sed -n 1p | cut -d"|" -f2; }'

# On the old machine: where hermes-family is, whether its code knows `backup --final`, whether this user may use Docker,
# and which command makes the backup there: ./family, or ./accounts when it is separate accounts that run there.
LOOK=$FOUND'
PATH=$PATH:/usr/local/bin
docker=no; ! docker ps >/dev/null 2>&1 || docker=yes
for dir in "$@" "$(folder)" \
		"$HOME/hermes-family" /srv/hermes-family /opt/hermes-family /mnt/*/hermes-family /media/*/hermes-family; do
	[ -f "$dir/scripts/family.py" ] || continue
	new=no; ! grep -q -e --final "$dir/scripts/family.py" || new=yes
	kind=family; [ ! -d "$dir/state" ] || case $(on | sed -n 1p) in family*) ;; *) kind=accounts ;; esac
	echo "found|$docker|$new|$kind|$dir"
	break
done'

numbered() { # the lines of $1 as a menu, newest first; $2 = the number to begin with
	printf '%s\n' "$1" | awk -F'|' -v n="$2" 'NF >= 4 {
		split("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec", month, " ")
		when = substr($1, 7, 2) " " month[substr($1, 5, 2) + 0] " " substr($1, 10, 2) ":" substr($1, 12, 2)
		printf "  %d) %s  %s\n", n++, when, $4 }'
}

pick() { # line number $2 of list $1 -> $size and $file
	local line
	line=$(printf '%s\n' "$1" | sed -n "$2p")
	[ -n "$line" ] || die "the new backup can't be found or read in $dir/backups on $machine"
	size=$(printf '%s' "$line" | cut -d'|' -f2)
	file=$(printf '%s' "$line" | cut -d'|' -f3)
	case $line in *'|not readable for '*) die "$file can't be read by you. On that machine: sudo chown \$USER '$file'" ;; esac
}

count() { printf '%s\n' "$1" | grep -c '|' || true; }

remote() { # a script for sh on the old machine, then its arguments
	local script=$1 arguments='' argument
	shift
	for argument; do arguments="$arguments '$(printf %s "$argument" | sed "s/'/'\\\\''/g")'"; done
	printf '%s\n' "$script" | "${SSH[@]}" "$machine" "sh -s --$arguments"
}

connect() { # one connection for everything, so a password is asked for once
	command -v ssh >/dev/null || die "ssh is not installed here"
	SSH=(ssh -o ControlMaster=auto -o "ControlPath=$work/%C" -o ControlPersist=900 -o ServerAliveInterval=15 -o ConnectTimeout=15)
	local said
	said=$("${SSH[@]}" "$machine" true </dev/null) || die "can't log in to $machine over SSH"
	[ -z "$said" ] || die "every login on $machine prints '$said', and that would end up in the copy. Remove that line there first."
}

choose_remote() { # the machine, then a backup there or a new one -> $file and $size
	local found docker new kind dir list total
	ask "Old machine, as user@address (for example you@100.64.0.5)"
	machine=$answer
	case $machine in '' | -* | *[!A-Za-z0-9@._:%-]*) die "'$machine' is not a login like user@address" ;; esac
	connect
	found=$(remote "$LOOK" | grep '^found|' | head -n 1) || true
	if [ -z "$found" ]; then
		ask "Which folder is hermes-family in on $machine"
		found=$(remote "$LOOK" "$answer" | grep '^found|' | head -n 1) || true
		found=${found:-"found|no|no|family|$answer"}
	fi
	docker=$(printf %s "$found" | cut -d'|' -f2)
	new=$(printf %s "$found" | cut -d'|' -f3)
	kind=$(printf %s "$found" | cut -d'|' -f4)
	[ "$kind" = accounts ] || kind=family
	dir=$(printf %s "$found" | cut -d'|' -f5-)
	list=$(remote "$LIST" "$dir/backups" | sort -r) || true
	total=$(count "$list")
	say
	say "Backups on $machine, in $dir/backups:"
	numbered "$list" 1
	if [ "$new" = yes ]; then
		say "  t) make a new one now, to try things out (Hermes there is off for about a minute)"
		say "  f) make the final one now (Hermes there then stays off: from here on this machine takes over)"
	fi
	if [ "$new" != yes ]; then
		say
		say "hermes-family there is too old to make a complete backup. Get the new version there first; this changes nothing"
		say "that is running. Then start this script again:"
		say "    ssh -t $machine 'cd \"$dir\" && git stash && git pull && git stash pop'"
		[ "$total" -gt 0 ] || exit 1
	fi
	ask "Which one" "$([ "$new" = yes ] && echo t || echo 1)"
	case $answer in
	t | f)
		[ "$new" = yes ] || die "not possible there yet"
		local option='' sudo=''
		[ "$answer" = t ] || option=--final
		[ "$docker" = yes ] || sudo=sudo
		"${SSH[@]}" -t "$machine" "cd '${dir//\'/\'\\\'\'}' && $sudo ./$kind backup $option${sudo:+ && sudo chown -R \$USER backups/}" </dev/tty || die "the backup on $machine did not work"
		list=$(remote "$LIST" "$dir/backups" | grep -vxF -e "$list") || true # the one that was not there before
		pick "$list" 1 ;;
	'' | *[!0-9]*) die "'$answer' is not one of the choices" ;;
	*) [ "$answer" -ge 1 ] && [ "$answer" -le "$total" ] || die "there is no backup $answer"; pick "$list" "$answer" ;;
	esac
}

fetch() { # $machine:$file into $dir/backups -> $backup. A copy that was cut off goes on where it stopped.
	local name have
	name=$(basename "$file")
	mkdir -p "$dir/backups"
	chmod 700 "$dir/backups"
	backup=$dir/backups/$name
	if [ ! -f "$backup" ]; then
		say "copying $name ($((size / 1000000 + 1)) MB)..."
		for _ in 1 2 3; do
			have=$(($(wc -c 2>/dev/null <"$backup.partial" || echo 0)))
			[ "$have" -lt "$size" ] || break
			# shellcheck disable=SC2016
			remote 'tail -c "+$2" "$1"' "$file" "$((have + 1))" >>"$backup.partial" || sleep 5
		done
		[ "$(($(wc -c <"$backup.partial")))" = "$size" ] || die "the copy was cut off. Run this again to go on with it."
		mv "$backup.partial" "$backup"
	fi
	case $name in
	hermes-data-*) # the older kind: its Signal accounts, .env and family.toml are separate files
		local extra
		for extra in "signal-data-${name#hermes-data-}" .env family.toml; do # beside it, or in the folder above
			# shellcheck disable=SC2016
			remote '[ -f "$1/$2" ] || set -- "$1/.." "$2"; ! [ -f "$1/$2" ] || cat "$1/$2"' "$(dirname "$file")" "$extra" >"$dir/backups/$extra"
			[ -s "$dir/backups/$extra" ] || rm "$dir/backups/$extra"
		done ;;
	esac
}

choose_tool() { # one Hermes for all, or accounts -> $tool
	local default=1
	[ ! -d "$dir/state" ] || default=2 # there are accounts in it already
	answer=$default
	if [ -z "$yes" ]; then
		say
		say "How should it run here?"
		say "  1) as it was: one Hermes for the whole family, with a hub"
		say "  2) as separate accounts: everybody gets a Hermes of their own that nobody else can get into"
		ask "Which one" "$default"
	fi
	case $answer in 1) tool=family ;; 2) tool=accounts ;; *) die "'$answer' is not one of the choices" ;; esac
}

main() {
	local from='' to='' options=() work machine='' file='' size=0 backup='' list total answer='' dir homes problem tool='' code SSH=()
	yes=''
	while [ $# -gt 0 ]; do
		case $1 in
		--from) from=${2:?--from needs a file}; shift 2 ;;
		--to) to=${2:?--to needs a directory}; shift 2 ;;
		--yes) yes=1; options+=(--yes); shift ;;
		--docker-storage) options+=("$1"); shift ;;
		--separate) tool=accounts; shift ;;
		--shared) tool=family; shift ;;
		--hub | --give) options+=("$1" "${2:?$1 needs a value}"); shift 2 ;;
		*) die "unknown option $1 (there are --from, --to, --yes, --separate, --shared and --docker-storage)" ;;
		esac
	done

	# What this needs, before any question.
	command -v docker >/dev/null || die "Docker is not installed. Install it, then run this again:
    curl -fsSL https://get.docker.com | sudo sh"
	if ! problem=$(docker ps 2>&1 >/dev/null); then
		case $problem in
		*"permission denied"*) die "you may not use Docker as $(id -un). Run this as root:
    curl -fsSL $URL -o move.sh
    sudo bash move.sh" ;;
		*) die "Docker is not running: $problem" ;;
		esac
	fi
	docker compose version >/dev/null 2>&1 || die "Docker's Compose plugin is missing: https://docs.docker.com/compose/install/linux/"
	command -v git >/dev/null || die "git is not installed. For example: sudo apt install git"
	umask 077 # backups hold keys and passwords
	work=$(mktemp -d)
	# shellcheck disable=SC2064
	trap "rm -rf '$work'" EXIT

	# Where: beside a stack that is already here, or in a new directory.
	dir=$(sh -c "$FOUND
		folder")
	[ -f "$dir/scripts/family.py" ] || dir=/srv/hermes-family
	[ -d "$dir" ] || { [ -w /srv ] || dir=$HOME/hermes-family; }
	dir=${to:-$dir}

	# Which backup.
	if [ -z "$from" ]; then
		homes=$HOME
		[ -z "${SUDO_USER:-}" ] || homes=$(getent passwd "$SUDO_USER" | cut -d: -f6)
		list=$(printf '%s\n' "$LIST" | sh -s -- "$PWD" "$homes" "$dir/backups" /srv /mnt /media | sort -r)
		total=$(count "$list")
		say "Backup"
		numbered "$list" 1
		say "  $((total + 1))) get one from another machine over SSH"
		ask "Which one" 1
		case $answer in '' | *[!0-9]*) die "'$answer' is not one of the choices" ;; esac
		if [ "$answer" = "$((total + 1))" ]; then
			choose_remote
		else
			[ "$answer" -ge 1 ] && [ "$answer" -le "$total" ] || die "there is no backup $answer"
			pick "$list" "$answer"
			backup=$file
		fi
	elif [ -f "$from" ]; then
		backup=$(cd "$(dirname "$from")" && pwd)/$(basename "$from")
	else
		case $from in
		-* | *[!A-Za-z0-9@._:%/\ -]*) die "$from not found" ;;
		*:/*) machine=${from%%:/*}; file=/${from#*:/} ;;
		*) die "$from not found" ;;
		esac
		connect
		# shellcheck disable=SC2016
		size=$(($(remote 'wc -c <"$1"' "$file"))) || die "$file can't be read on $machine"
	fi
	if [ -z "$to" ] && [ -z "$yes" ]; then
		ask "Directory" "$dir"
		dir=$answer
	fi
	# shellcheck disable=SC2088  # typed as an answer, so no shell has replaced it
	case $dir in /*) ;; '~' | '~/'*) dir=$HOME${dir#'~'} ;; *) dir=$PWD/$dir ;; esac

	case $(basename "${backup:-$file}") in
	hermes-accounts-*) tool=accounts ;;
	hermes-data-*) tool=${tool:-family} ;; # too old for anything else
	*) [ -n "$tool" ] || choose_tool ;;
	esac
	if [ -f "$dir/scripts/family.py" ]; then
		knows() { grep -q -s -e --final "$dir/scripts/$tool.py"; } # whether the code that is there can do it
		if ! knows && [ -z "$yes" ]; then
			say
			ask "$dir has an older version of hermes-family. Get the new one? Your settings stay (y/n)" y
			case $answer in [yY]*) git -C "$dir" pull -q --ff-only --autostash </dev/null || true ;; esac
		fi
		[ -z "$(git -C "$dir" ls-files -u 2>/dev/null)" ] ||
			die "your own changes and the new version are about the same lines. Choose between them first: cd $dir && git status"
		knows || die "$dir has an older hermes-family. Update it first: cd $dir && git stash && git pull && git stash pop"
	elif [ -n "$(ls -A "$dir" 2>/dev/null)" ]; then
		die "$dir is not empty and is not hermes-family. Choose another directory."
	else
		(umask 022 && git clone -q "$REPO" "$dir" </dev/null) || die "could not get hermes-family into $dir"
	fi
	[ -n "$backup" ] || fetch
	cd "$dir"
	if [ -n "$yes" ]; then
		"./$tool" restore "$backup" ${options[@]+"${options[@]}"} </dev/null
	else
		"./$tool" restore "$backup" ${options[@]+"${options[@]}"} </dev/tty
	fi
}

main "$@"
exit
