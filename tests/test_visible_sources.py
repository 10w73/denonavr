"""Resolve duplicate labels only among inputs exposed to the caller."""

from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree

import pytest

from denonavr import DenonAVR
from denonavr.const import AVR, AVR_X, AVR_X_2016


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [AVR, AVR_X, AVR_X_2016])
@pytest.mark.parametrize("hidden, show_all", [(True, False), (False, False), (True, True)])
async def test_visible_source_labels(model, hidden, show_all, caplog):
    """Hidden PHONO must not displace a visible line input renamed Phono."""
    receiver = DenonAVR("192.0.2.1", show_all_inputs=show_all)
    device = receiver.input._device
    device.receiver = model
    device.use_avr_2016_update = model == AVR_X_2016
    status = ElementTree.fromstring(f"""
        <item>
          <InputFuncList><v>CD</v><v>PHONO</v></InputFuncList>
          <RenameSource><v>Phono</v><v>Phono</v></RenameSource>
          <SourceDelete><v>USE</v><v>{"DEL" if hidden else "USE"}</v></SourceDelete>
        </item>""")
    app = ElementTree.fromstring(f"""
        <rx>
          <cmd cmd_text="GetRenameSource"><functionrename>
            <list><name>CD</name><rename>Phono   </rename></list>
            <list><name>PHONO</name><rename>Phono   </rename></list>
          </functionrename></cmd>
          <cmd cmd_text="GetDeletedSource"><functiondelete>
            <list><FuncName>CD</FuncName><use>1</use></list>
            <list><FuncName>PHONO</FuncName><use>{int(not hidden)}</use></list>
          </functiondelete></cmd>
        </rx>""")
    with (
        patch.object(type(receiver.input), "async_get_sources_deviceinfo",
                     side_effect=lambda: {"CD": "CD", "PHONO": "PHONO"}),
        patch.object(type(device.api), "async_get_xml", return_value=status),
        patch.object(type(device.api), "async_post_appcommand", return_value=app),
        patch.object(type(device.api), "async_get_command", new_callable=AsyncMock) as send,
    ):
        await receiver.input.async_update_inputfuncs()
        await receiver.input.async_update_inputfuncs()
        warnings = [r for r in caplog.records if "non-unique" in r.message]
        if hidden and not show_all:
            assert receiver.input_func_list == ["Phono"]
            assert not warnings
            await receiver.async_set_input_func("Phono")
            send.assert_awaited_once_with(device.urls.command_sel_src + "CD")
        else:
            assert set(receiver.input_func_list) == {"CD", "PHONO"}
            assert len(warnings) == 2
