on run argv
    set targetTTY to item 1 of argv
    tell application id "com.googlecode.iterm2"
        repeat with w in windows
            repeat with t in tabs of w
                repeat with s in sessions of t
                    if tty of s is targetTTY then
                        select s
                        select t
                        select w
                        activate
                        return "selected"
                    end if
                end repeat
            end repeat
        end repeat
    end tell
end run
