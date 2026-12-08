// slvideo screen
// Version 2.3 (2026-12-08)
//
// Puts the synchronized slvideo player on one face of this prim. What plays
// is chosen in Jellyfin ("Play On" -> Second Life); this script only shows it.
//
// Clicks on the screen go to the player, so the owner touches any other face
// for the menu:
//   Reload  reload the player page for everyone
//   Reset   clear the screen's media and set it again; this revives viewers
//           whose media for the face got stuck (they show nothing at all)
//   Info    list which faces carry media
//   Mode    General: the title centred near the bottom (for films and shows)
//           Music Video: "Title" over "Artist" at the bottom right
// Music Video mode goes back to General by itself once nobody has watched for
// 5 minutes (the same rule that stops slvideo when unwatched). The mode is kept
// in the face's media address, so it survives a script reset.
// The menu title also names the face you touched, to help find face numbers.
// Messages go to the owner only, and only when asked (Info) or on failure.

// Keep in step with the version comment at the top.
string VERSION = "2.3";

// The face that shows the player. Touch the prim as its owner: the menu names
// the face you touched.
integer SCREEN_FACE = 3;

// The player's address: your slvideo server's public HTTPS URL, ending in "/".
// CHANGE THIS before use. To use another address without editing the script
// (say, for testing), put it in this prim's description and reset the script.
string DEFAULT_URL = "https://video.example.com/sl/";
string PLAYER_URL;

// Size of the web page drawn on the face. 16:9 suits most video.
integer WIDTH = 1280;
integer HEIGHT = 720;

integer gListen;
integer gDialogUntil;      // unix time the open menu stops listening
string gMode = "general";  // "general" or "music"
integer gUnwatched;        // minutes in a row with nobody watching (Music Video mode)
integer IDLE_MINUTES = 5;  // back to General after this long unwatched

// The player page for the current mode.
string pageUrl()
{
    if (gMode == "music") return PLAYER_URL + "?mode=music";
    return PLAYER_URL;
}

// The mode the face already shows (it outlives script resets).
string faceMode()
{
    string url = llList2String(llGetPrimMediaParams(SCREEN_FACE, [PRIM_MEDIA_CURRENT_URL]), 0);
    if (llSubStringIndex(url, "mode=music") >= 0) return "music";
    return "general";
}

// One timer serves both the open menu (timeout) and the unwatched check.
updateTimer()
{
    if (gMode == "music" || gDialogUntil) llSetTimerEvent(60.0);
    else llSetTimerEvent(0.0);
}

setMode(string m)
{
    gMode = m;
    gUnwatched = 0;
    show(pageUrl());
    updateTimer();
}

string playerUrl()
{
    string d = llStringTrim(llGetObjectDesc(), STRING_TRIM);
    if (llSubStringIndex(d, "http://") == 0 || llSubStringIndex(d, "https://") == 0) return d;
    return DEFAULT_URL;
}

// "https://host:port/path" -> "host:port", so only the player's site is allowed.
string hostOf(string url)
{
    integer i = llSubStringIndex(url, "://");
    string rest = llGetSubString(url, i + 3, -1);
    integer slash = llSubStringIndex(rest, "/");
    if (slash >= 0) rest = llGetSubString(rest, 0, slash - 1);
    return rest;
}

show(string url)
{
    integer status = llSetPrimMediaParams(SCREEN_FACE, [
        PRIM_MEDIA_HOME_URL, pageUrl(),
        PRIM_MEDIA_CURRENT_URL, url,
        PRIM_MEDIA_AUTO_PLAY, TRUE,
        PRIM_MEDIA_AUTO_SCALE, TRUE,
        PRIM_MEDIA_AUTO_ZOOM, FALSE,
        PRIM_MEDIA_FIRST_CLICK_INTERACT, TRUE,
        PRIM_MEDIA_WIDTH_PIXELS, WIDTH,
        PRIM_MEDIA_HEIGHT_PIXELS, HEIGHT,
        PRIM_MEDIA_CONTROLS, PRIM_MEDIA_CONTROLS_MINI,
        // Clicks reach the page (for "click for sound"), but nobody can
        // navigate the face away from the player.
        PRIM_MEDIA_PERMS_INTERACT, PRIM_MEDIA_PERM_ANYONE,
        PRIM_MEDIA_PERMS_CONTROL, PRIM_MEDIA_PERM_NONE,
        PRIM_MEDIA_WHITELIST_ENABLE, TRUE,
        PRIM_MEDIA_WHITELIST, hostOf(PLAYER_URL)
    ]);
    if (status != STATUS_OK)
        llOwnerSay("slvideo: setting media on face " + (string)SCREEN_FACE + " failed (status " + (string)status + ").");
}

// Which faces carry media, and what they show.
info()
{
    integer n = llGetNumberOfSides();
    integer f;
    string out = "slvideo " + VERSION + ": screen face " + (string)SCREEN_FACE + " of " + (string)n
        + ", player " + PLAYER_URL + ", mode " + gMode;
    for (f = 0; f < n; ++f)
    {
        list m = llGetPrimMediaParams(f, [PRIM_MEDIA_CURRENT_URL, PRIM_MEDIA_AUTO_PLAY]);
        if (llList2String(m, 0) != "")
            out += "\nface " + (string)f + ": " + llList2String(m, 0)
                + " autoplay=" + (string)llList2Integer(m, 1);
    }
    llOwnerSay(out);
}

default
{
    state_entry()
    {
        PLAYER_URL = playerUrl();
        gMode = faceMode();
        show(pageUrl());
        updateTimer();
    }

    on_rez(integer param)
    {
        llResetScript();
    }

    touch_start(integer n)
    {
        key who = llDetectedKey(0);
        if (who != llGetOwner()) return;
        integer chan = -1 - (integer)llFrand(1000000000.0);
        llListenRemove(gListen);
        gListen = llListen(chan, "", who, "");
        gDialogUntil = llGetUnixTime() + 60;
        updateTimer();
        llDialog(who, "slvideo " + VERSION + "\nScreen face: " + (string)SCREEN_FACE
            + "\nYou touched face: " + (string)llDetectedTouchFace(0)
            + "\nMode: " + llList2String(["General", "Music Video"], gMode == "music"),
            ["Mode", "Reload", "Reset", "Info"], chan);
    }

    listen(integer chan, string name, key id, string msg)
    {
        if (msg == "Mode")
        {
            // Keep listening for the answer.
            gDialogUntil = llGetUnixTime() + 60;
            llDialog(id, "Screen mode (now " + llList2String(["General", "Music Video"], gMode == "music") + ")\n"
                + "General: title centred near the bottom.\n"
                + "Music Video: title over artist, bottom right.", ["General", "Music Video"], chan);
            return;
        }
        llListenRemove(gListen);
        gDialogUntil = 0;
        updateTimer();
        if (msg == "General" || msg == "Music Video")
        {
            string m = "general";
            if (msg == "Music Video") m = "music";
            if (m != gMode) setMode(m);
            llOwnerSay("slvideo: screen mode " + msg + ".");
        }
        else if (msg == "Reload")
        {
            // A changed URL makes every viewer reload the page.
            string sep = "?";
            if (gMode == "music") sep = "&";
            show(pageUrl() + sep + "r=" + (string)llGetUnixTime());
            llOwnerSay("slvideo: reloading the player for everyone.");
        }
        else if (msg == "Reset")
        {
            llClearPrimMedia(SCREEN_FACE);
            show(pageUrl());
            llOwnerSay("slvideo: screen media reset for everyone.");
        }
        else if (msg == "Info") info();
    }

    timer()
    {
        if (gDialogUntil && llGetUnixTime() >= gDialogUntil)
        {
            llListenRemove(gListen);
            gDialogUntil = 0;
        }
        // Music Video mode: is anyone watching? (slvideo's /stats counts connected viewers.)
        if (gMode == "music") llHTTPRequest(PLAYER_URL + "stats", [], "");
        updateTimer();
    }

    http_response(key req, integer status, list meta, string body)
    {
        if (gMode != "music" || status != 200) return;
        if ((integer)llJsonGetValue(body, ["viewers"]) > 0) gUnwatched = 0;
        else if (++gUnwatched >= IDLE_MINUTES) setMode("general");
    }
}
