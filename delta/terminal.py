"""Interactive front end for the checkout-local Delta commands."""
from tempfile import NamedTemporaryFile


def terminal(sessions, command):
    current = None
    print("Delta mathematical discovery notebook")
    while True:
        try:
            if current:
                print(f"\n{current}  |  run, show, extend, new, open, quit")
            else:
                print("\nChoose new, open, or quit.")
            action = input("delta> ").strip().lower()
            if action in ('quit', 'exit', 'q'):
                return 0
            if action == 'new':
                name = input("Session name> ").strip()
                print("Enter your question. Finish with a line containing only a period.")
                lines = []
                while True:
                    line = input()
                    if line == '.':
                        break
                    lines.append(line)
                mode = input("Mode [exchange] (solo, independent, exchange, swarm)> ").strip() or 'exchange'
                calls = input("Lifetime model calls [configured default]> ").strip()
                with NamedTemporaryFile(mode='w', encoding='utf-8') as problem:
                    problem.write('\n'.join(lines))
                    problem.flush()
                    args = ['init', name, '--problem', problem.name, '--mode', mode]
                    if calls:
                        args.extend(['--calls', calls])
                    if command(args) == 0:
                        current = name
            elif action == 'open':
                names = sorted(path.parent.name for path in sessions.glob('*/archive.sqlite'))
                if not names:
                    print("No saved sessions. Choose new to create one.")
                    continue
                for i, name in enumerate(names, 1):
                    print(f"{i:>3}  {name!r}")
                choice = input("Session name or number> ").strip()
                if choice in names:
                    selected = choice
                elif choice in {str(i) for i in range(1, len(names) + 1)}:
                    selected = names[int(choice) - 1]
                else:
                    print("Unknown session.")
                    continue
                if command(['show', selected]) == 0:
                    current = selected
            elif current and action in ('show', 'run'):
                command([action, current])
                if action == 'run':
                    command(['show', current])
            elif current and action == 'extend':
                extra = input("Additional model calls> ").strip()
                command(['extend', current, extra])
            elif action:
                print("Choose one of the displayed commands.")
        except EOFError:
            print()
            return 0
        except KeyboardInterrupt:
            print("\nInterrupted. Choose a command to continue.")
        except FileExistsError:
            print("Session already exists. Choose open to resume it.")
        except SystemExit as exc:
            # argparse prints its own validation errors. Other CLI errors carry a message.
            if isinstance(exc.code, str):
                print(exc.code)
        except (OSError, UnicodeError) as exc:
            print(f"Local file or encoding error: {type(exc).__name__}")
