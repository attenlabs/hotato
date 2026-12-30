# docs/media/hotato-check-demo.gif: the core loop on the bundled call.
# check finds the talk-over and names the Vapi setting; pin saves it as a
# contract; prove fails on the frozen call, then passes against the bundled
# stand-in agent that yields (--replay-agent demo). Bare commands only: --brief
# is the CLI's own short output, so the screen is exactly what a user gets and
# no line passes 80 columns. frame.py --poster-last makes the finished screen
# the first frame. Run through scripts/render_readme_media.sh.
Source docs/media/src/theme.tape
Output build/hero.gif

Hide
Type `cd "$HOTATO_DEMO/work" && export PATH="$HOTATO_DEMO/.venv/bin:$PATH" PS1='\[\e[38;2;255;90;31m\]$\[\e[0m\] ' && clear`
Enter
Sleep 300ms
Show

Type `hotato check --demo --brief`
Sleep 300ms
Enter
Sleep 200ms
Wait+Line@60s /^\$\s*$/
Sleep 1.4s
Type `hotato pin apx-6b6440627a76 --brief`
Sleep 300ms
Enter
Sleep 200ms
Wait+Line@60s /^\$\s*$/
Sleep 1.4s
Type `hotato prove --contracts contracts --brief`
Sleep 300ms
Enter
Sleep 200ms
Wait+Line@60s /^\$\s*$/
Sleep 1.4s
Type `hotato prove --contracts contracts --brief --replay-agent demo`
Sleep 300ms
Enter
Sleep 200ms
Wait+Line@60s /^\$\s*$/
Sleep 1.4s
