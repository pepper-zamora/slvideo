// slvideo_stats.lsl  version 1.2  (2026-12-07)
//
// Floating text above this prim with slvideo's live numbers, three lines:
//   Video:   bitrate of the stream each viewer receives
//   Viewers: connections to slvideo, one per avatar watching (three avatars
//            at one screen count three)
//   Total:   video x viewers (what the proxy sends out)
// While nothing is cast (the idle image) the bitrate and total are 0.
//
// Data: GET <stats URL> -> {"mode", "bitrate" (bits/s), "viewers", "total" (bits/s)}.
// Set DEFAULT_URL below to your slvideo server's public address followed by
// "stats". To override it without editing the script, put another URL in this
// prim's description (starting with http) and reset the script.

string VERSION = "1.2";
string DEFAULT_URL = "https://video.example.com/sl/stats";   // CHANGE THIS
float INTERVAL = 10.0;           // seconds between updates
vector COLOR = <0.6, 1.0, 0.6>;
vector COLOR_IDLE = <0.7, 0.7, 0.7>;
vector COLOR_ERROR = <1.0, 0.5, 0.4>;

key gRequest;

string statsUrl()
{
    string d = llStringTrim(llGetObjectDesc(), STRING_TRIM);
    if (llSubStringIndex(d, "http") == 0) return d;
    return DEFAULT_URL;
}

// bits/s -> "7.74 Mb/s" (two decimals, integer math so LSL's float formatting doesn't show)
string mbps(integer bps)
{
    integer hundredths = (bps + 5000) / 10000;
    integer whole = hundredths / 100;
    integer frac = hundredths % 100;
    string f = (string)frac;
    if (frac < 10) f = "0" + f;
    return (string)whole + "." + f + " Mb/s";
}

poll()
{
    gRequest = llHTTPRequest(statsUrl(),
        [HTTP_METHOD, "GET", HTTP_BODY_MAXLENGTH, 1024, HTTP_VERIFY_CERT, TRUE], "");
}

default
{
    state_entry()
    {
        llSetText("slvideo stats " + VERSION + "\nwaiting for data...", COLOR_IDLE, 1.0);
        poll();
        llSetTimerEvent(INTERVAL);
    }

    on_rez(integer p) { llResetScript(); }

    timer() { poll(); }

    http_response(key id, integer status, list meta, string body)
    {
        if (id != gRequest) return;
        if (status != 200)
        {
            llSetText("slvideo stats: no answer (HTTP " + (string)status + ")", COLOR_ERROR, 1.0);
            return;
        }
        string mode = llJsonGetValue(body, ["mode"]);
        integer rate = (integer)llJsonGetValue(body, ["bitrate"]);
        integer viewers = (integer)llJsonGetValue(body, ["viewers"]);
        integer total = (integer)llJsonGetValue(body, ["total"]);
        vector c = COLOR;
        if (mode != "video") c = COLOR_IDLE;
        llSetText("Video: " + mbps(rate)
            + "\nViewers: " + (string)viewers
            + "\nTotal: " + mbps(total), c, 1.0);
    }

    touch_start(integer n)
    {
        llRegionSayTo(llDetectedKey(0), 0, "slvideo stats " + VERSION + ", from " + statsUrl());
        poll();
    }
}
