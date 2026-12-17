/**
@file    TwinLink.cpp
@brief   HA-pair link between two reflectors sharing a LOCAL_PREFIX
@author  GeuReflector
@date    2026-04-15

\verbatim
SvxReflector - An audio reflector for connecting SvxLink Servers
Copyright (C) 2003-2026 Tobias Blomberg / SM0SVX

This program is free software; you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation; either version 2 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program; if not, write to the Free Software
Foundation, Inc., 59 Temple Place, Suite 330, Boston, MA  02111-1307  USA
\endverbatim
*/


/****************************************************************************
 *
 * System Includes
 *
 ****************************************************************************/

#include <iostream>
#include <sstream>
#include <random>
#include <cmath>


/****************************************************************************
 *
 * Project Includes
 *
 ****************************************************************************/

#include <AsyncConfig.h>
#include <AsyncTcpConnection.h>


/****************************************************************************
 *
 * Local Includes
 *
 ****************************************************************************/

#include "TwinLink.h"
#include "ReflectorMsg.h"
#include "Reflector.h"
#include "TGHandler.h"
#include <Log.h>


/****************************************************************************
 *
 * Namespaces to use
 *
 ****************************************************************************/

using namespace std;
using namespace Async;
using namespace sigc;


namespace {

// Byte-bound and strip control chars / ':' from an identifier coming over
// the wire. Matches the sanitizer used in TrunkLink for node-list entries;
// the twin partner is HMAC-authenticated but wire data still flows into
// logs and /status JSON, so keep the same hygiene.
std::string sanitizeIdent(const std::string& in, size_t max_len)
{
  std::string out;
  out.reserve(std::min(in.size(), max_len));
  for (char c : in)
  {
    unsigned char u = static_cast<unsigned char>(c);
    if (u < 0x20 || u == 0x7f) continue;
    if (c == ':') continue;
    out += c;
    if (out.size() >= max_len) break;
  }
  return out;
}

std::string sanitizeText(const std::string& in, size_t max_bytes)
{
  std::string out;
  out.reserve(std::min(in.size(), max_bytes));
  for (char c : in)
  {
    unsigned char u = static_cast<unsigned char>(c);
    if (u < 0x20 || u == 0x7f) continue;
    out += c;
    if (out.size() >= max_bytes) break;
  }
  return out;
}

void sanitizeJsonStrings(Json::Value& v, unsigned depth = 0)
{
  static constexpr unsigned MAX_DEPTH       = 8;
  static constexpr Json::ArrayIndex MAX_LEN = 256;
  static constexpr size_t MAX_STR_BYTES     = 1024;
  if (depth >= MAX_DEPTH)
  {
    v = Json::Value();
    return;
  }
  if (v.isString())
  {
    v = sanitizeText(v.asString(), MAX_STR_BYTES);
  }
  else if (v.isArray())
  {
    if (v.size() > MAX_LEN) v.resize(MAX_LEN);
    for (Json::ArrayIndex i = 0; i < v.size(); ++i)
    {
      sanitizeJsonStrings(v[i], depth + 1);
    }
  }
  else if (v.isObject())
  {
    auto names = v.getMemberNames();
    if (names.size() > MAX_LEN)
    {
      for (size_t i = MAX_LEN; i < names.size(); ++i)
      {
        v.removeMember(names[i]);
      }
      names.resize(MAX_LEN);
    }
    for (const auto& k : names)
    {
      sanitizeJsonStrings(v[k], depth + 1);
    }
  }
}

} /* anonymous namespace */


/****************************************************************************
 *
 * TwinLink public methods
 *
 ****************************************************************************/

TwinLink::TwinLink(Reflector* reflector, Async::Config& cfg)
  : m_reflector(reflector), m_cfg(cfg),
    m_peer_port(5304),
    m_peer_id_config("TWIN"),
    m_priority(0), m_peer_priority(0),
    m_inbound_con(nullptr),
    m_heartbeat_timer(1000, Timer::TYPE_PERIODIC, false),
    m_ob_hello_received(false),
    m_ob_hb_tx_cnt(0), m_ob_hb_rx_cnt(0),
    m_ib_hello_received(false),
    m_ib_hb_tx_cnt(0), m_ib_hb_rx_cnt(0)
{
  // Generate a random priority nonce for tie-breaking (once, for lifetime)
  std::random_device rd;
  std::mt19937 rng(rd());
  std::uniform_int_distribution<uint32_t> dist;
  m_priority = dist(rng);

  m_heartbeat_timer.expired.connect(
      mem_fun(*this, &TwinLink::heartbeatTick));

  m_con.connected.connect(mem_fun(*this, &TwinLink::onConnected));
  m_con.disconnected.connect(mem_fun(*this, &TwinLink::onDisconnected));
  m_con.frameReceived.connect(mem_fun(*this, &TwinLink::onFrameReceived));
  m_con.setMaxFrameSize(ReflectorMsg::MAX_POSTAUTH_FRAME_SIZE);
} /* TwinLink::TwinLink */


TwinLink::~TwinLink(void)
{
  m_heartbeat_timer.setEnable(false);
  if (m_inbound_con)
  {
    m_inbound_con->disconnect();
    m_inbound_con = nullptr;
  }
  m_con.disconnect();
} /* TwinLink::~TwinLink */


bool TwinLink::initialize(void)
{
  // HOST
  if (!m_cfg.getValue(m_peer_id_config, "HOST", m_peer_host)
      || m_peer_host.empty())
  {
    geulog::error("twin", "[TWIN] Missing HOST in [TWIN] section");
    return false;
  }

  // PORT (optional, default 5304)
  std::string port_str;
  if (m_cfg.getValue(m_peer_id_config, "PORT", port_str) && !port_str.empty())
  {
    m_peer_port = static_cast<uint16_t>(std::atoi(port_str.c_str()));
  }

  // SECRET
  if (!m_cfg.getValue(m_peer_id_config, "SECRET", m_secret)
      || m_secret.empty())
  {
    geulog::error("twin", "[TWIN] Missing SECRET in [TWIN] section");
    return false;
  }

  // LOCAL_PREFIX — must be present; both partners must share the same value
  if (!m_cfg.getValue("GLOBAL", "LOCAL_PREFIX", m_local_prefix)
      || m_local_prefix.empty())
  {
    geulog::error("twin", "[TWIN] Missing LOCAL_PREFIX in [GLOBAL]");
    return false;
  }

  geulog::info("twin", "TWIN: partner=", m_peer_host, ":", m_peer_port,
               " local_prefix=", m_local_prefix,
               " priority=", m_priority);

  m_con.addStaticSRVRecord(0, 0, 0, m_peer_port, m_peer_host);
  m_con.setReconnectMinTime(2000);
  m_con.setReconnectMaxTime(30000);
  m_con.connect();

  return true;
} /* TwinLink::initialize */


void TwinLink::acceptInboundConnection(Async::FramedTcpConnection* con,
                                       const MsgPeerHello& hello)
{
  if (m_inbound_con != nullptr)
  {
    // If the existing inbound's socket is already closed, drop our
    // reference to it and accept the new connection — the old one's
    // disconnect signal may not have fired yet (e.g. partner crashed
    // without a clean FIN).
    if (!m_inbound_con->isConnected())
    {
      geulog::info("twin", "TWIN: replacing stale inbound connection");
      m_inbound_con = nullptr;
      m_ib_hello_received = false;
    }
    else
    {
      geulog::warn("twin", "TWIN: Already have an inbound connection, rejecting new one");
      con->disconnect();
      return;
    }
  }

  m_inbound_con = con;
  m_peer_priority = hello.priority();
  m_ib_hello_received = true;
  m_ib_hb_tx_cnt = 0;
  m_ib_hb_rx_cnt = 0;
  m_heartbeat_timer.setEnable(true);

  // Wire inbound frame handler to our message dispatcher
  con->frameReceived.connect(mem_fun(*this, &TwinLink::onFrameReceived));
  // Wire disconnect handler so we clear m_inbound_con when the remote
  // end goes away, otherwise the next reconnect is rejected above.
  con->disconnected.connect(
      [this](Async::TcpConnection* c,
             Async::TcpConnection::DisconnectReason /*reason*/) {
        if (m_inbound_con == c)
        {
          geulog::info("twin", "TWIN: inbound disconnected");
          m_inbound_con = nullptr;
          m_ib_hello_received = false;
          m_ib_hb_tx_cnt = 0;
          m_ib_hb_rx_cnt = 0;
        }
      });

  m_peer_id_received = hello.id();
  geulog::info("twin", "TWIN: Accepted inbound from ", con->remoteHost(), ":",
      con->remotePort(), " peer='", hello.id(),
      "' priority=", m_peer_priority);

  // Send our hello back on the inbound connection
  sendMsgOnInbound(MsgPeerHello(m_peer_id_config, m_local_prefix,
                                  m_priority, m_secret,
                                  MsgPeerHello::ROLE_TWIN));
} /* TwinLink::acceptInboundConnection */


void TwinLink::onLocalTalkerUpdated(uint32_t tg,
                                    const std::string& callsign)
{
  if (!isActive()) return;
  if (callsign.empty())
  {
    sendMsg(MsgPeerTalkerStop(tg));
  }
  else
  {
    sendMsg(MsgPeerTalkerStart(tg, callsign));
  }
} /* TwinLink::onLocalTalkerUpdated */


void TwinLink::onLocalAudio(uint32_t tg,
                            const std::vector<uint8_t>& audio)
{
  if (!isActive()) return;
  sendMsg(MsgPeerAudio(tg, audio));
} /* TwinLink::onLocalAudio */


void TwinLink::onLocalFlush(uint32_t tg)
{
  if (!isActive()) return;
  sendMsg(MsgPeerFlush(tg));
} /* TwinLink::onLocalFlush */


void TwinLink::onExternalTrunkTalkerStart(uint32_t tg,
                                          const std::string& peer_id,
                                          const std::string& callsign)
{
  if (!isActive()) return;
  sendMsg(MsgTwinExtTalkerStart(tg, peer_id, callsign));
} /* TwinLink::onExternalTrunkTalkerStart */


void TwinLink::onExternalTrunkTalkerStop(uint32_t tg,
                                          const std::string& peer_id)
{
  if (!isActive()) return;
  sendMsg(MsgTwinExtTalkerStop(tg, peer_id));
} /* TwinLink::onExternalTrunkTalkerStop */


void TwinLink::onLocalNodeListUpdated(
    const std::vector<MsgPeerNodeList::NodeEntry>& nodes)
{
  if (!isActive()) return;
  sendMsg(MsgPeerNodeList(nodes));
} /* TwinLink::onLocalNodeListUpdated */


bool TwinLink::isActive(void) const
{
  return (m_con.isConnected() && m_ob_hello_received) ||
         (m_inbound_con != nullptr && m_ib_hello_received);
} /* TwinLink::isActive */


Json::Value TwinLink::statusJson(void) const
{
  Json::Value obj(Json::objectValue);
  obj["host"]               = m_peer_host;
  obj["port"]               = m_peer_port;
  obj["connected"]          = isActive();
  obj["outbound_connected"] = m_con.isConnected();
  obj["outbound_hello"]     = m_ob_hello_received;
  obj["inbound_connected"]  = (m_inbound_con != nullptr);
  obj["inbound_hello"]      = m_ib_hello_received;
  obj["local_prefix"]       = m_local_prefix;
  obj["peer_id"]            = m_peer_id_received;
  obj["priority"]           = static_cast<Json::UInt>(m_priority);
  obj["peer_priority"]      = static_cast<Json::UInt>(m_peer_priority);

  Json::Value nodes_arr(Json::arrayValue);
  for (const auto& n : m_partner_nodes)
  {
    Json::Value entry = n.status.isObject() ? n.status
                                            : Json::Value(Json::objectValue);
    entry["callsign"] = n.callsign;
    entry["tg"]       = static_cast<Json::UInt>(n.tg);
    if (n.lat != 0.0f || n.lon != 0.0f)
    {
      entry["lat"] = n.lat;
      entry["lon"] = n.lon;
    }
    if (!n.qth_name.empty()) entry["qth_name"] = n.qth_name;
    if (!n.sat_id.empty())   entry["sat_id"]   = n.sat_id;
    entry["isTalker"] =
        (TGHandler::instance()->trunkTalkerForTG(n.tg) == n.callsign);
    nodes_arr.append(entry);
  }
  obj["nodes"] = nodes_arr;

  return obj;
} /* TwinLink::statusJson */


/****************************************************************************
 *
 * TwinLink private methods
 *
 ****************************************************************************/

void TwinLink::onConnected(void)
{
  geulog::info("twin", "TWIN: outbound connected to ", m_peer_host, ":", m_peer_port);
  m_ob_hello_received = false;
  m_ob_hb_tx_cnt = 0;
  m_ob_hb_rx_cnt = 0;
  m_heartbeat_timer.setEnable(true);

  sendMsgOnOutbound(MsgPeerHello(m_peer_id_config, m_local_prefix,
                                   m_priority, m_secret,
                                   MsgPeerHello::ROLE_TWIN));
} /* TwinLink::onConnected */


void TwinLink::onDisconnected(TcpConnection* /*con*/,
                              TcpConnection::DisconnectReason reason)
{
  geulog::info("twin", "TWIN: outbound disconnected: ",
      TcpConnection::disconnectReasonStr(reason));
  m_ob_hello_received = false;
  m_ob_hb_tx_cnt = 0;
  m_ob_hb_rx_cnt = 0;

  // Disable heartbeat timer if inbound is also down
  if (m_inbound_con == nullptr)
  {
    m_heartbeat_timer.setEnable(false);
  }

  clearPartnerStateIfInactive();

  // TcpPrioClient auto-reconnects — nothing else to do
} /* TwinLink::onDisconnected */


void TwinLink::onFrameReceived(FramedTcpConnection* con,
                               std::vector<uint8_t>& data)
{
  bool is_inbound = (con == m_inbound_con);
  bool hello_done = is_inbound ? m_ib_hello_received : m_ob_hello_received;

  auto buf = reinterpret_cast<const char*>(data.data());
  stringstream ss;
  ss.write(buf, data.size());

  ReflectorMsg header;
  if (!header.unpack(ss))
  {
    geulog::error("twin", "TWIN: Failed to unpack frame header");
    return;
  }

  // Only allow hello and heartbeat before hello exchange completes
  if (!hello_done &&
      header.type() != MsgPeerHello::TYPE &&
      header.type() != MsgPeerHeartbeat::TYPE)
  {
    geulog::warn("twin", "TWIN: Ignoring message type=", header.type(), " before hello");
    return;
  }

  // Reset RX heartbeat counter for the correct connection
  if (is_inbound)
  {
    m_ib_hb_rx_cnt = 0;
  }
  else
  {
    m_ob_hb_rx_cnt = 0;
  }

  switch (header.type())
  {
    case MsgPeerHello::TYPE:
      handleMsgPeerHello(ss, is_inbound);
      break;
    case MsgPeerHeartbeat::TYPE:
      handleMsgPeerHeartbeat();
      break;
    case MsgPeerTalkerStart::TYPE:
      handleMsgPeerTalkerStart(ss);
      break;
    case MsgPeerTalkerStop::TYPE:
      handleMsgPeerTalkerStop(ss);
      break;
    case MsgPeerAudio::TYPE:
      handleMsgPeerAudio(ss);
      break;
    case MsgPeerFlush::TYPE:
      handleMsgPeerFlush(ss);
      break;
    case MsgPeerNodeList::TYPE:
      handleMsgPeerNodeList(ss);
      break;
    case MsgTwinExtTalkerStart::TYPE:
      handleMsgTwinExtTalkerStart(ss);
      break;
    case MsgTwinExtTalkerStop::TYPE:
      handleMsgTwinExtTalkerStop(ss);
      break;
    case MsgPeerClientConnected::TYPE:
      handleMsgPeerClientConnected(ss);
      break;
    case MsgPeerClientDisconnected::TYPE:
      handleMsgPeerClientDisconnected(ss);
      break;
    case MsgPeerClientRx::TYPE:
      handleMsgPeerClientRx(ss);
      break;
    case MsgPeerClientStatus::TYPE:
      handleMsgPeerClientStatus(ss);
      break;
    default:
      // Unknown / not-yet-implemented types silently ignored for now
      break;
  }
} /* TwinLink::onFrameReceived */


void TwinLink::handleMsgPeerHello(std::istream& is, bool is_inbound)
{
  // Inbound hellos are already handled by acceptInboundConnection.
  // A duplicate arriving here means the peer re-sent — ignore it silently.
  if (is_inbound)
  {
    return;
  }

  // Hello on outbound = peer's reply to our outbound hello
  MsgPeerHello msg;
  if (!msg.unpack(is))
  {
    geulog::error("twin", "TWIN: Failed to unpack MsgPeerHello");
    return;
  }

  if (msg.role() != MsgPeerHello::ROLE_TWIN)
  {
    geulog::error("twin", "TWIN: peer sent role=", int(msg.role()),
        " but we expect ROLE_TWIN");
    m_con.disconnect();
    return;
  }

  // Verify shared secret via HMAC
  if (!msg.verify(m_secret))
  {
    geulog::error("twin", "TWIN: HMAC authentication failed — peer '", msg.id(),
        "' sent invalid secret");
    m_con.disconnect();
    return;
  }

  // Both partners must share the same LOCAL_PREFIX
  if (msg.localPrefix() != m_local_prefix)
  {
    geulog::error("twin", "TWIN: local_prefix mismatch: ours='",
        m_local_prefix, "' theirs='", msg.localPrefix(), "'");
    m_con.disconnect();
    return;
  }

  m_peer_priority = msg.priority();
  m_peer_id_received = msg.id();
  m_ob_hello_received = true;

  geulog::info("twin", "TWIN: hello from partner '", msg.id(),
      "' priority=", m_peer_priority, " (authenticated)");
} /* TwinLink::handleMsgPeerHello */


void TwinLink::handleMsgPeerTalkerStart(std::istream& is)
{
  MsgPeerTalkerStart msg;
  if (!msg.unpack(is))
  {
    geulog::error("twin", "TWIN: Failed to unpack MsgPeerTalkerStart");
    return;
  }
  // setTrunkTalkerForTGViaPeer records peer attribution and fires
  // trunkTalkerUpdated → onTrunkTalkerUpdated in Reflector, which broadcasts
  // MsgTalkerStart to all local clients on this TG and emits the correct
  // peer/<twin_id>/talker/<tg>/start MQTT topic.
  TGHandler::instance()->setTrunkTalkerForTGViaPeer(
      msg.tg(), msg.callsign(), m_peer_id_config);
  m_partner_talkers[msg.tg()] = msg.callsign();
} /* TwinLink::handleMsgPeerTalkerStart */


void TwinLink::handleMsgPeerTalkerStop(std::istream& is)
{
  MsgPeerTalkerStop msg;
  if (!msg.unpack(is))
  {
    geulog::error("twin", "TWIN: Failed to unpack MsgPeerTalkerStop");
    return;
  }
  // clearTrunkTalkerForTG fires trunkTalkerUpdated → onTrunkTalkerUpdated,
  // which broadcasts MsgTalkerStop and MsgUdpFlushSamples to local clients.
  m_partner_talkers.erase(msg.tg());
  TGHandler::instance()->clearTrunkTalkerForTG(msg.tg());
} /* TwinLink::handleMsgPeerTalkerStop */


void TwinLink::handleMsgPeerAudio(std::istream& is)
{
  MsgPeerAudio msg;
  if (!msg.unpack(is))
  {
    geulog::error("twin", "TWIN: Failed to unpack MsgPeerAudio");
    return;
  }
  if (msg.audio().empty()) return;
  const uint32_t tg = msg.tg();
  MsgUdpAudio udp_msg(msg.audio());
  // Deliver to clients with this TG selected AND to passive monitors of it,
  // matching TrunkLink::handleMsgPeerAudio. A plain selected-only TgFilter
  // silently dropped monitor-only listeners on the non-sticky twin when the
  // audio arrived via the trunk->twin mirror (see test_X5).
  m_reflector->broadcastUdpMsg(udp_msg,
      ReflectorClient::mkOrFilter(
        ReflectorClient::TgFilter(tg),
        ReflectorClient::mkAndFilter(
          ReflectorClient::TgMonitorFilter(tg),
          ReflectorClient::mkAndFilter(
            ReflectorClient::PassiveObserverFilter(),
            ReflectorClient::EarliestMonitorTalkerFilter(tg)))));
  m_reflector->forwardAudioToSatellitesExcept(nullptr, tg, msg.audio());
} /* TwinLink::handleMsgPeerAudio */


void TwinLink::handleMsgPeerFlush(std::istream& is)
{
  MsgPeerFlush msg;
  if (!msg.unpack(is))
  {
    geulog::error("twin", "TWIN: Failed to unpack MsgPeerFlush");
    return;
  }
  const uint32_t tg = msg.tg();
  // Pairs with the audio mirror above — same selected-OR-monitor filter so a
  // monitor-only listener on the non-sticky twin also gets the flush.
  m_reflector->broadcastUdpMsg(MsgUdpFlushSamples(),
      ReflectorClient::mkOrFilter(
        ReflectorClient::TgFilter(tg),
        ReflectorClient::mkAndFilter(
          ReflectorClient::TgMonitorFilter(tg),
          ReflectorClient::mkAndFilter(
            ReflectorClient::PassiveObserverFilter(),
            ReflectorClient::EarliestMonitorTalkerFilter(tg)))));
  m_reflector->forwardFlushToSatellitesExcept(nullptr, tg);
} /* TwinLink::handleMsgPeerFlush */


void TwinLink::handleMsgPeerHeartbeat(void)
{
  // RX counter already reset in onFrameReceived
} /* TwinLink::handleMsgPeerHeartbeat */


void TwinLink::handleMsgTwinExtTalkerStart(std::istream& is)
{
  MsgTwinExtTalkerStart msg;
  if (!msg.unpack(is))
  {
    geulog::error("twin", "TWIN: Failed to unpack MsgTwinExtTalkerStart");
    return;
  }
  // setTrunkTalkerForTGViaPeer records peer attribution and fires
  // trunkTalkerUpdated → Reflector::onTrunkTalkerUpdated, which broadcasts
  // MsgTalkerStart to local clients.  That handler does NOT call back into
  // TwinLink, so there is no echo loop.
  TGHandler::instance()->setTrunkTalkerForTGViaPeer(
      msg.tg(), msg.callsign(), msg.peerId());
  m_partner_talkers[msg.tg()] = msg.callsign();
} /* TwinLink::handleMsgTwinExtTalkerStart */


void TwinLink::handleMsgTwinExtTalkerStop(std::istream& is)
{
  MsgTwinExtTalkerStop msg;
  if (!msg.unpack(is)) return;
  // Only clear if this peer still holds the TG — avoids racing a newer talker
  // that took over after the stop was queued on the wire.
  if (TGHandler::instance()->peerIdForTG(msg.tg()) == msg.peerId())
  {
    m_partner_talkers.erase(msg.tg());
    TGHandler::instance()->setTrunkTalkerForTGViaPeer(
        msg.tg(), "", msg.peerId());
  }
} /* TwinLink::handleMsgTwinExtTalkerStop */


void TwinLink::handleMsgPeerNodeList(std::istream& is)
{
  MsgPeerNodeList msg;
  if (!msg.unpack(is))
  {
    geulog::error("twin", "TWIN: Failed to unpack MsgPeerNodeList");
    return;
  }

  std::vector<MsgPeerNodeList::NodeEntry> sanitized;
  sanitized.reserve(msg.nodes().size());
  unsigned dropped = 0;
  for (const auto& n : msg.nodes())
  {
    MsgPeerNodeList::NodeEntry e;
    e.callsign = sanitizeIdent(n.callsign, 32);
    if (e.callsign.empty())
    {
      ++dropped;
      continue;
    }
    e.tg       = n.tg;
    e.qth_name = sanitizeText(n.qth_name, 64);
    if (std::isfinite(n.lat) && std::isfinite(n.lon) &&
        n.lat >= -90.0f && n.lat <= 90.0f &&
        n.lon >= -180.0f && n.lon <= 180.0f)
    {
      e.lat = n.lat;
      e.lon = n.lon;
    }
    e.status = n.status;
    sanitizeJsonStrings(e.status);
    e.sat_id = sanitizeIdent(n.sat_id, 64);
    sanitized.push_back(std::move(e));
  }
  if (dropped > 0)
  {
    geulog::warn("twin", "TWIN: dropped ", dropped,
                 " node list entrie(s) with empty/invalid callsign");
  }

  // Fan out to MQTT / Redis via the same path TrunkLink uses, keyed on
  // the twin's peer_id.  Keeps /status, MQTT and Redis consistent.
  m_reflector->onPeerNodeList(peerId(), sanitized);
  m_partner_nodes = std::move(sanitized);
} /* TwinLink::handleMsgPeerNodeList */


void TwinLink::clearPartnerStateIfInactive(void)
{
  if (isActive()) return;
  releasePartnerTalkers();
  if (m_partner_nodes.empty()) return;
  m_partner_nodes.clear();
  // Empty roster drives onPeerNodeList's tombstone cleanup — it will
  // clearPeerNode each callsign previously cached under peerId() in
  // Redis and publish an empty list to MQTT.
  m_reflector->onPeerNodeList(peerId(),
      std::vector<MsgPeerNodeList::NodeEntry>{});
} /* TwinLink::clearPartnerStateIfInactive */


void TwinLink::releasePartnerTalkers(void)
{
  // The partner can no longer send a stop, so release its talkers or their
  // TGs stay blocked. Skip a TG that someone else has taken over since,
  // including the same station now reaching us directly over a trunk.
  for (const auto& kv : m_partner_talkers)
  {
    if (TGHandler::instance()->trunkTalkerForTG(kv.first) == kv.second &&
        !m_reflector->trunkHoldsTalker(kv.first))
    {
      TGHandler::instance()->clearTrunkTalkerForTG(kv.first);
    }
  }
  m_partner_talkers.clear();
} /* TwinLink::releasePartnerTalkers */


void TwinLink::heartbeatTick(Async::Timer* /*t*/)
{
  // Outbound heartbeat
  if (m_con.isConnected())
  {
    if (++m_ob_hb_tx_cnt >= TWIN_HB_TX_THRESHOLD)
    {
      sendMsgOnOutbound(MsgPeerHeartbeat());
      m_ob_hb_tx_cnt = 0;
    }
    if (++m_ob_hb_rx_cnt >= TWIN_HB_RX_THRESHOLD)
    {
      geulog::warn("twin", "TWIN: outbound RX timeout, disconnecting");
      m_con.disconnect();
      // TcpPrioClient parks in StateDisconnected after a manual disconnect
      // and won't auto-retry; re-arm explicitly so the link recovers.
      m_con.connect();
      m_ob_hb_rx_cnt = 0;
    }
  }

  // Inbound heartbeat
  if (m_inbound_con != nullptr && m_inbound_con->isConnected())
  {
    if (++m_ib_hb_tx_cnt >= TWIN_HB_TX_THRESHOLD)
    {
      sendMsgOnInbound(MsgPeerHeartbeat());
      m_ib_hb_tx_cnt = 0;
    }
    if (++m_ib_hb_rx_cnt >= TWIN_HB_RX_THRESHOLD)
    {
      geulog::warn("twin", "TWIN: inbound RX timeout, disconnecting");
      m_inbound_con->disconnect();
      m_inbound_con = nullptr;
      m_ib_hb_rx_cnt = 0;
      m_ib_hello_received = false;
    }
  }

  // Disable timer when both connections are down
  if (!m_con.isConnected() && m_inbound_con == nullptr)
  {
    m_heartbeat_timer.setEnable(false);
  }

  clearPartnerStateIfInactive();
} /* TwinLink::heartbeatTick */


bool TwinLink::sendMsg(const ReflectorMsg& msg)
{
  if (m_con.isConnected() && m_ob_hello_received)
  {
    sendMsgOnOutbound(msg);
    return true;
  }
  if (m_inbound_con != nullptr && m_inbound_con->isConnected()
      && m_ib_hello_received)
  {
    sendMsgOnInbound(msg);
    return true;
  }
  return false;
} /* TwinLink::sendMsg */


void TwinLink::sendMsgOnOutbound(const ReflectorMsg& msg)
{
  if (!m_con.isConnected()) return;
  ostringstream ss;
  ReflectorMsg header(msg.type());
  if (!header.pack(ss) || !msg.pack(ss))
  {
    geulog::error("twin", "TWIN: Failed to pack message type=", msg.type());
    return;
  }
  m_ob_hb_tx_cnt = 0;
  m_con.write(ss.str().data(), ss.str().size());
} /* TwinLink::sendMsgOnOutbound */


void TwinLink::sendMsgOnInbound(const ReflectorMsg& msg)
{
  if (m_inbound_con == nullptr || !m_inbound_con->isConnected()) return;
  ostringstream ss;
  ReflectorMsg header(msg.type());
  if (!header.pack(ss) || !msg.pack(ss))
  {
    geulog::error("twin", "TWIN: Failed to pack message type=", msg.type());
    return;
  }
  m_ib_hb_tx_cnt = 0;
  m_inbound_con->write(ss.str().data(), ss.str().size());
} /* TwinLink::sendMsgOnInbound */


void TwinLink::sendClientConnected(const std::string& callsign,
                                   uint32_t tg,
                                   const std::string& ip)
{
  if (!isActive()) return;
  sendMsg(MsgPeerClientConnected(callsign, tg, ip));
} /* TwinLink::sendClientConnected */


void TwinLink::sendClientDisconnected(const std::string& callsign)
{
  if (!isActive()) return;
  sendMsg(MsgPeerClientDisconnected(callsign));
} /* TwinLink::sendClientDisconnected */


void TwinLink::sendClientRx(const std::string& callsign,
                            const std::string& rx_json)
{
  if (!isActive()) return;
  sendMsg(MsgPeerClientRx(callsign, rx_json));
} /* TwinLink::sendClientRx */


void TwinLink::sendClientStatus(const std::string& callsign,
                                const std::string& status_json)
{
  if (!isActive()) return;
  sendMsg(MsgPeerClientStatus(callsign, status_json));
} /* TwinLink::sendClientStatus */


void TwinLink::handleMsgPeerClientConnected(std::istream& is)
{
  MsgPeerClientConnected msg;
  if (!msg.unpack(is))
  {
    geulog::error("twin",
        "Failed to unpack MsgPeerClientConnected from twin '",
        m_peer_id_config, "'");
    return;
  }
  Json::Value payload;
  payload["tg"] = static_cast<Json::UInt>(msg.tg());
  payload["ip"] = msg.ip();
  if (m_reflector->mqtt() != nullptr)
  {
    m_reflector->mqtt()->publishPeerClientEvent(
        m_peer_id_config, msg.callsign(), "connected", payload, false);
  }
} /* TwinLink::handleMsgPeerClientConnected */


void TwinLink::handleMsgPeerClientDisconnected(std::istream& is)
{
  MsgPeerClientDisconnected msg;
  if (!msg.unpack(is))
  {
    geulog::error("twin",
        "Failed to unpack MsgPeerClientDisconnected from twin '",
        m_peer_id_config, "'");
    return;
  }
  Json::Value payload(Json::objectValue);
  if (m_reflector->mqtt() != nullptr)
  {
    m_reflector->mqtt()->publishPeerClientEvent(
        m_peer_id_config, msg.callsign(), "disconnected", payload, false);
  }
} /* TwinLink::handleMsgPeerClientDisconnected */


void TwinLink::handleMsgPeerClientRx(std::istream& is)
{
  MsgPeerClientRx msg;
  if (!msg.unpack(is))
  {
    geulog::error("twin",
        "Failed to unpack MsgPeerClientRx from twin '", m_peer_id_config, "'");
    return;
  }
  if (msg.rxJson().size() > 65536u) return;
  Json::Value rx_json;
  std::istringstream ss(msg.rxJson());
  Json::CharReaderBuilder rb;
  std::string err;
  if (!Json::parseFromStream(rb, ss, &rx_json, &err))
  {
    return;
  }
  if (m_reflector->mqtt() != nullptr)
  {
    m_reflector->mqtt()->publishPeerClientEvent(
        m_peer_id_config, msg.callsign(), "rx", rx_json, true);  // retained
  }
} /* TwinLink::handleMsgPeerClientRx */


void TwinLink::handleMsgPeerClientStatus(std::istream& is)
{
  MsgPeerClientStatus msg;
  if (!msg.unpack(is))
  {
    geulog::error("twin",
        "Failed to unpack MsgPeerClientStatus from twin '",
        m_peer_id_config, "'");
    return;
  }
  if (msg.statusJson().size() > 65536u) return;
  Json::Value status_json;
  std::istringstream ss(msg.statusJson());
  Json::CharReaderBuilder rb;
  std::string err;
  if (!Json::parseFromStream(rb, ss, &status_json, &err))
  {
    return;
  }
  if (m_reflector->mqtt() != nullptr)
  {
    m_reflector->mqtt()->publishPeerClientEvent(
        m_peer_id_config, msg.callsign(), "status", status_json, true);  // retained
  }
} /* TwinLink::handleMsgPeerClientStatus */


/*
 * This file has not been truncated
 */
