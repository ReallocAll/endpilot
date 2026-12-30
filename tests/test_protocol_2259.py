"""Pinned native multi-version negotiation and representative packet contracts."""
import base64
import json
import struct
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from endpilot import Client, LoginRefused
from endpilot.authentication import OfflineIdentity
from endpilot.login import JoinSession, _validate_join, request_network_settings
from endpilot.protocol import DEFAULT_PROTOCOL, Protocol, read_batch, write_batch
from endpilot.transport._nethernet_http import _protocol_number


class Protocol2259Tests(TestCase):
    def test_versioned_packet_families_and_helpers(self):
        self.assertEqual(DEFAULT_PROTOCOL, 2259)
        self.assertEqual(Protocol().number, 2259)
        self.assertEqual(Client().protocol.number, 2259)
        self.assertEqual(Client(protocol=2225).protocol.number, 2225)
        self.assertEqual(Client(protocol=None).protocol.number, 2259)
        self.assertFalse(Protocol(2193).supports_feature("xbox_login"))
        for number in (2193, 2225, 2259):
            with self.subTest(number=number):
                protocol = Protocol(number)
                b = protocol.binding
                output = b.CommandOutput(success_count=1, messages=[
                    b.CommandOutputMessage(message_id="test", successful=True, params=["result"])
                ])
                updates = ([b.DataStoreUpdate(variable_name="a", data=1., update_count=1),
                            b.DataStoreChange(variable_name="a", update_count=2, new_data=True),
                            b.DataStoreRemoval(variable_name="a")] if number == 2259 else [
                            b.DataStoreUpdate(data_store_name="a", property="test", data=1., property_update_count=1),
                            b.DataStoreChange(data_store_name="a", property="test", update_count=2, new_data=True),
                            b.DataStoreRemoval(data_store_name="a")])
                packets = [
                    b.CommandOutputPacket(output=output),
                    b.StartGamePacket(settings=b.LevelSettings(), server_configuration_join_info=b.ServerConfigurationJoinInfo()),
                    b.ClientboundDataStorePacket(updates=updates),
                    b.PlayerAuthInputPacket(client_tick=5, input_mode=b.InputMode.TOUCH),
                    b.InventoryTransactionPacket(),
                    b.ItemStackRequestPacket(),
                ]
                for packet in packets:
                    self.assertEqual(protocol.decode(protocol.encode(packet)), packet)
        old, new = Protocol(2225), Protocol(2259)
        self.assertTrue(new.supports_feature("xbox_login"))
        self.assertTrue(new.supports_feature("ordinary_survival_actions"))

    def test_new_wire_fields_and_local_login_version(self):
        old, new = Protocol(2225), Protocol(2259)
        old_pack=old.binding.ResourcePackStackPacket(include_editor_packs=True)
        new_pack=new.binding.ResourcePackStackPacket(editor_pack_types=new.binding.EditorPackType.ANNOTATION)
        self.assertEqual(old.decode(old.encode(old_pack)),old_pack)
        self.assertEqual(new.decode(new.encode(new_pack)),new_pack)
        self.assertNotEqual(old.encode(old_pack).body,new.encode(new_pack).body)
        for protocol, version in ((old,"1.26.66"),(new,"1.26.70")):
            raw=OfflineIdentity("LocalUser").login_request("localhost:19132",protocol=protocol.number)
            length=struct.unpack_from("<i",raw)[0]
            client_length=struct.unpack_from("<i",raw,4+length)[0]
            token=raw[8+length:8+length+client_length].decode()
            encoded=token.split(".")[1]
            claims=json.loads(base64.urlsafe_b64decode(encoded+"="*(-len(encoded)%4)))
            self.assertEqual(claims["GameVersion"],version)


class NetworkSettings2259Tests(IsolatedAsyncioTestCase):
    async def test_native_network_settings_negotiation(self):
        for number in (2193,2225,2259):
            protocol=Protocol(number)
            b=protocol.binding
            _validate_join(protocol,8,"en_US",5,online=number!=2193)
            extra={"sctp_recovery_profile":b.SctpRecoveryProfile.FAST} if number==2259 else {}
            response=b.NetworkSettingsPacket(compression_threshold=256,**extra)
            sent=[]
            class Connection:
                async def send(self,batch):
                    sent.extend(read_batch(batch))
                async def recv(self):
                    return write_batch([protocol.encode(response)])
            self.assertEqual(await request_network_settings(Connection(),protocol),response)
            self.assertEqual(len(sent),1)
            self.assertEqual(protocol.decode(sent[0]).client_network_version,number)

    async def test_advertised_protocol_not_build_name(self):
        for version in ("1.26.70.1","1.26.71.1"):
            selected=[]
            transport=SimpleNamespace(send=AsyncMock(),recv=AsyncMock(return_value=write_batch([
                Protocol().encode(Protocol().binding.NetworkSettingsPacket())
            ])))
            async def dial(_on_protocol):
                number=_protocol_number({"protocol":2259,"version":version})
                await _on_protocol(number)
                return transport
            async def joined(negotiate,identity,address,timeline,clock,**kwargs):
                link, protocol, _ = await negotiate(clock)
                self.assertIs(link,transport)
                selected.append(protocol.number)
                return SimpleNamespace()
            with patch.object(JoinSession,"_join_connected",side_effect=joined):
                await JoinSession._connect_transport(
                    dial,OfflineIdentity("LocalUser"),"localhost:19132",None,5,None,None,
                    _online_join=None,_candidate_transport=None)
            self.assertEqual(selected,[2259])
        async def unknown(_on_protocol):
            await _on_protocol(_protocol_number({"protocol":999999,"version":"1.26.70.1"}))
            self.fail("Unsupported protocol must be rejected before linking")
        with patch.object(JoinSession,"_join_connected",new_callable=AsyncMock) as joined:
            with self.assertRaisesRegex(ValueError,"unsupported Bedrock protocol 999999"):
                await JoinSession._connect_transport(
                    unknown,OfflineIdentity("LocalUser"),"localhost:19132",None,5,None,None,
                    _online_join=None,_candidate_transport=None)
            joined.assert_not_called()

    async def test_network_settings_retry_requires_unadvertised_directional_refusal(self):
        for advertised, pin, reason, expected in (
            (None, None, "LOGIN_FAILED_SERVER_OLD", [2259, 2225, 2193]),
            (2259, None, "LOGIN_FAILED_SERVER_OLD", [2259]),
            (None, 2225, "LOGIN_FAILED_SERVER_OLD", [2225]),
            (None, None, "LOGIN_FAILED_CLIENT_OLD", [2259]),
            (None, None, "LOGIN_FAILED_SERVER_FULL_SUB_CLIENT", [2259]),
        ):
            with self.subTest(advertised=advertised, pin=pin, reason=reason):
                attempts, closed = [], []

                class Link:
                    async def send(self, batch):
                        raw, = read_batch(batch)
                        number = Protocol().decode(raw).client_network_version
                        attempts.append(number)
                        self.protocol = Protocol(number)

                    async def recv(self):
                        b = self.protocol.binding
                        reply = (b.NetworkSettingsPacket() if self.protocol.number == 2193 else
                                 b.PlayStatusPacket(status=b.PlayStatus[reason]))
                        return write_batch([self.protocol.encode(reply)])

                    async def close(self):
                        closed.append(self.protocol.number)

                async def dial(_on_protocol=None):
                    self.assertEqual(attempts, closed)
                    if _on_protocol is not None:
                        await _on_protocol(advertised)
                    return Link()

                async def joined(negotiate, identity, address, timeline, clock, **kwargs):
                    _, protocol, _ = await negotiate(clock)
                    self.assertEqual(protocol.number, 2193)
                    return SimpleNamespace()

                with patch.object(JoinSession, "_join_connected", side_effect=joined):
                    session = JoinSession._connect_transport(
                        dial, OfflineIdentity("LocalUser"), "localhost:19132",
                        Protocol(pin) if pin else None, 5, None, None,
                        _online_join=None, _candidate_transport=None,
                    )
                    if len(expected) == 1:
                        with self.assertRaises(LoginRefused):
                            await session
                        self.assertEqual(closed, expected)
                    else:
                        await session
                        self.assertEqual(closed, expected[:-1])
                self.assertEqual(attempts, expected)
