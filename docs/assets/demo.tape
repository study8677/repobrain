# Run from the repository root with Python 3.10+, Git, rb-context, VHS, ttyd,
# Chrome and FFmpeg on PATH. Use "vhs docs/assets/demo.tape" to re-record.
# The Python example creates temporary checkouts, calls rb-context once and
# renders its JSON. Pass --json to the example to inspect the source response.
Output docs/assets/demo.gif
Set Shell bash
Set FontSize 24
Set FontFamily "Menlo"
Set Width 1120
Set Height 542
Set Padding 34
Set Theme "Catppuccin Mocha"
Set Framerate 12
Set TypingSpeed 40ms

Hide
Type@1ms "export PS1='$ '; unset PROMPT_COMMAND NO_COLOR; clear"
Enter
Sleep 200ms
Type@1ms '# What could a change to issue_refund affect?'
Enter
Sleep 250ms
Show
Type "python docs/examples/refund_demo.py"
Sleep 300ms
Enter
Sleep 7s
