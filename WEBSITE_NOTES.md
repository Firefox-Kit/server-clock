# What to consider for different websites

How exactly Server Clock can show a server's time depends on the website. In a test of 493 websites on December 22, 2026, compared with internet time (NTP):

| Result | Websites |
|---|---|
| Right within the uncertainty shown (or at most 0.04 seconds outside it) | 462 (94%) |
| Off by about 0.1 to 1.5 seconds, more than the uncertainty shown | 20 |
| Off by 1.7 to 86 seconds, mostly because the server's own clock was wrong | 5 |
| Could not be measured at least once | 6 |

## Before an important moment

1. **Enter the address of the page you will use.** The home page and the ticket or registration page often run on different servers.
2. **Enter it a few minutes early.** The first value is a rough one. It gets more exact within seconds, and the measurements after that show whether it is stable.
3. **Allow for the uncertainty.** At ±500 ms, the server may reach 10:00:00 at any moment between 09:59:59.5 and 10:00:00.5 on this clock.
4. **Set an alarm if the website may be overloaded.** If the server stops answering, the clock resets to zero after three failed measurements in a row. While an alarm is set, it keeps running.

## What you see and what to do

The measuring method is shown at the bottom of the window. Error messages are in the log.

| Method or message | What it says about the website | What to do |
|---|---|---|
| `HTTP Date header`, small uncertainty | The normal case. Most websites stay below ±50 ms. | Nothing |
| `HTTP Date header`, about ±500 ms | The server is of a type that can send its time up to 1 second late, such as Microsoft IIS. | Allow for the whole range. It sometimes narrows after a few minutes. |
| `Page expiry time` | The same type of server, but its pages contain a more exact time. | Nothing |
| `HTTP Date + Age headers`, about ±1500 ms | You are getting a stored copy of the page, not a fresh answer. | Try a page that changes for every visitor, such as the search page. This helped on 2 of 4 websites tried. |
| `(server clocks disagree)` | Several servers with different clocks answer in turn. | Use the time as a rough guide only. |
| `JSON API timestamp` | The address belongs to a time service. | Nothing |
| `No Date header or JSON timestamp in response` | The website does not send its time, or a security check answers first. | This address cannot be measured. Try another one of the same website. |
| `Server time is not advancing (cached response)` | Only an old stored copy is available. | Try another address of the same website. |
| `Connection timed out`, `refused` or `reset` | The website is overloaded, or it blocks programs like this one. | Check whether it opens in your browser, or try another address. |

## What the program cannot tell you

- **Whether a small uncertainty can be trusted.** Some servers send a late time without any sign of it. If **Change** in the log keeps jumping by 100 ms or more, do not rely on the milliseconds. A steady value is no proof either.
- **Whose clock is wrong.** Enter a second website to find out. If **Offset** is about the same, your PC's clock is off, which does not affect the server time shown. If only one website differs, it is probably that server's clock. The program shows it as it is.
- **Which server decides.** A website may open its sale by the clock of another server than the one that answers the address you entered.

## Choosing an address

- **Pages that need a sign-in:** the program does not use your browser's sign-in. If the page sends it on to a login or waiting page, it measures the server of that page. Use a page that opens without signing in.
- **Links that do something:** do not enter links for signing out, ordering or confirming, or links that work only once. The program requests the address again every minute.
- **Websites abroad:** the clock uses your PC's time zone. Convert the announced time first.
