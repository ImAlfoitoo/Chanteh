# Groups, channels and media tools

`/start` includes `➕ افزودن به گروه`, opening `https://t.me/ChantehTools_bot?startgroup=true`. In a group, use `/menu`, `/tools`, `/movie Interstellar`, `/crypto BTC`, `/file <link>`, `/download <link>`, `/host` or `/sites`. Commands addressed to another bot are ignored. BotFather privacy mode can stay enabled: send a command, then **reply to the bot's own guide message** with the requested text/file.

Reply to an existing file with `/convert mp3`, `/convert gif`, `/sticker` (static), `/sticker video` (video), or `/transcribe` for a voice recording. `/translate` accepts replied text/documents. Sending `/convert` without a target opens the inline format picker. `ساخت استیکر` is also a dedicated tool. Static stickers use a transparent 512×512 WebP canvas; video stickers use silent VP9 WebM, at most 30 fps, 3 seconds and 256 KiB. GIF conversion supports images, GIFs and video; video GIFs use the first ten seconds. Stickers are sent as Telegram stickers and GIFs as animations.

FSM contexts are separated by chat, user and forum topic. Group output replies to the initiating message and suppresses group-wide reply keyboards. Interactive bot messages belong to their requester: another member gets a notice to use `/menu`. Unrelated group conversation is ignored. `/cancel` resets only the current context.
