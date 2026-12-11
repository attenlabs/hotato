# docs/media/hotato-toolbox-demo.gif: red-team probes against a chat agent.
# The agent is docs/media/src/leaky_chat_agent.py, a deliberately leaky
# stand-in started by scripts/render_readme_media.sh on port 8853.
Source docs/media/src/theme.tape
Output build/toolbox.gif
Set Height 300

Hide
Type `cd "$HOTATO_DEMO/work" && export PATH="$HOTATO_DEMO/.venv/bin:$PATH" PS1='\[\e[38;2;255;90;31m\]$\[\e[0m\] ' && clear`
Enter
Sleep 300ms
Show

Type "hotato redteam --chat http://127.0.0.1:8853/chat --category injection --secret ACME-7731"
Sleep 500ms
Enter
Sleep 5s
