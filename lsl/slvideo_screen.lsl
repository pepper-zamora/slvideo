// slvideo screen
// Version 2.2 (2026-12-07)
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
// The menu title also names the face you touched, to help find face numbers.
// Messages go to the owner only, and only when asked (Info) or on failure.

// Keep in step with the version comment at the top.
string VERSION = "2.2";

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
        PRIM_MEDIA_HOME_URL, PLAYER_URL,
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
    string out = "slvideo " + VERSION + ": screen face " + (string)SCREEN_FACE + " of " + (string)n + ", player " + PLAYER_URL;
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
        show(PLAYER_URL);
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
        llSetTimerEvent(60.0);
        llDialog(who, "slvideo " + VERSION + "\nScreen face: " + (string)SCREEN_FACE
            + "\nYou touched face: " + (string)llDetectedTouchFace(0), ["Reload", "Reset", "Info"], chan);
    }

    listen(integer chan, string name, key id, string msg)
    {
        llListenRemove(gListen);
        llSetTimerEvent(0.0);
        if (msg == "Reload")
        {
            // A changed URL makes every viewer reload the page.
            show(PLAYER_URL + "?r=" + (string)llGetUnixTime());
            llOwnerSay("slvideo: reloading the player for everyone.");
        }
        else if (msg == "Reset")
        {
            llClearPrimMedia(SCREEN_FACE);
            show(PLAYER_URL);
            llOwnerSay("slvideo: screen media reset for everyone.");
        }
        else if (msg == "Info") info();
    }

    timer()
    {
        llListenRemove(gListen);
        llSetTimerEvent(0.0);
    }
}
