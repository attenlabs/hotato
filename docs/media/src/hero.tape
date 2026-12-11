# docs/media/hotato-check-demo.gif: the core loop on the bundled call.
# check finds the talk-over and names the Vapi setting; pin saves it as a
# contract; prove fails on the frozen call, then passes against the bundled
# stand-in agent that yields. Each output is trimmed by the pipe shown in the
# command, so every line on screen is the CLI's own and none wraps (80 columns).
# frame.py --poster-last makes the finished screen the first frame.
# Run through scripts/render_readme_media.sh.
Source docs/media/src/theme.tape
Output build/hero.gif

Hide
Type `cd "$HOTATO_DEMO/work" && export PATH="$HOTATO_DEMO/.venv/bin:$PATH" PS1='\[\e[38;2;255;90;31m\]$\[\e[0m\] ' PS2='\[\e[38;2;154;164;175m\]>\[\e[0m\] ' && clear`
Enter
Sleep 300ms
Show

Type `hotato check --demo 2>/dev/null \`
Enter
Type `  | grep -E 'CRIT|change|report' | cut -d';' -f1 | tr -s ' '`
Sleep 300ms
Enter
Sleep 1.6s
Type `hotato pin apx-6b6440627a76 | grep created`
Sleep 300ms
Enter
Sleep 1.2s
Type `hotato prove --contracts contracts | head -1`
Sleep 300ms
Enter
Sleep 1.6s
Type `hotato prove --contracts contracts --replay-agent \`
Enter
Type `  'cmd:python -m hotato.demo_agent --fixed' | head -1 | cut -d'(' -f1`
Sleep 300ms
Enter
Sleep 2s
