# docs/media/hotato-check-demo.gif: the core loop on the bundled call.
# check finds the talk-over and names the Vapi setting; pin saves it as a
# contract; prove fails (exit 1) on the frozen call, then passes against the
# bundled stand-in agent that yields. Run through scripts/render_readme_media.sh.
Source docs/media/src/theme.tape
Output build/hero.gif
Set Height 620

Hide
Type `cd "$HOTATO_DEMO/work" && export PATH="$HOTATO_DEMO/.venv/bin:$PATH" PS1='\[\e[38;2;255;90;31m\]$\[\e[0m\] ' && clear`
Enter
Sleep 300ms
Show

Type "hotato check --demo --platform vapi"
Sleep 500ms
Enter
Sleep 5s

Hide
Type "clear"
Enter
Sleep 200ms
Show

Type "hotato pin apx-6b6440627a76 | head -4"
Sleep 400ms
Enter
Sleep 1.8s
Type "hotato prove --contracts contracts"
Sleep 400ms
Enter
Sleep 2.5s
Type "hotato prove --contracts contracts --replay-agent 'cmd:python -m hotato.demo_agent --fixed'"
Sleep 400ms
Enter
Sleep 5s
