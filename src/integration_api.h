#pragma once

// Lightweight LAN status/control endpoint for Home Assistant and local tools.
// Call frequently from the Arduino loop; it never runs in an audio task.
void integrationApiUpdate(bool networkReady);

