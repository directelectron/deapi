# File containing the Client for connecting to the DE-Server
#
# Last update: 2025-11-13
# cfrancis@directelectron.com


# Python System imports
import socket
import sys
import struct
import time
import os
import logging
import mmap
from datetime import datetime
from time import sleep
import re
import threading
from typing import List, Union, Tuple

import numpy as np

# External package imports
from PIL import Image
import numpy

# Internal package imports
from deapi.data_types import (
    FrameType,
    PixelFormat,
    Attributes,
    Histogram,
    PropertySpec,
    PropertySpecifications,
    PropertyType,
    PropertyAllowableType,
    MovieBufferStatus,
    MovieBufferInfo,
    DataType,
    PropertyCollection,
    VirtualMask,
    VirtualImageInfo,
    Result,
)


from deapi.buffer_protocols import pb
from deapi.version import version, commandVersion
from deapi.version import commandVersion as cVersion
from deapi.wrappers import write_only, disable_scan, deprecated_argument

if sys.platform.startswith("win"):
    import win32event
    import win32api


## the commandInfo contains [VERSION_MAJOR.VERSION_MINOR.VERSION_PATCH.VERSION_REVISION]


logLevel = logging.INFO
logging.basicConfig(format="%(asctime)s DE %(levelname)-8s %(message)s", level=logLevel)
log = logging.getLogger("DECameraClientLib")


def print_info():
    log.info(f"DEAPI Version: {version} (Command Version: {commandVersion})")
    log.info("Python    : " + sys.version.split("(")[0])
    log.info("DEClient  : " + version)
    log.info("CommandVer: " + str(commandVersion))
    log.info("logLevel  : " + str(logging.getLevelName(logLevel)))


class Client:
    """A class for connecting to the DE-Server

    Examples
    --------
    >>> client = Client()
    >>> client.connect()
    >>> client["Exposure Time (seconds)"]
    """

    def __init__(self):
        self.commandVersion = commandVersion
        self.read_only = False
        #: How many acquisitions this client has started, and when the last one was sent
        #: (time.monotonic). SimulatedGpuFrames times its frames from these: a short
        #: simulated acquisition can be over before its consumer first asks.
        self.acquisitions_started = 0
        self.acquisition_started_at = 0.0

    def set_log_level(self, level):
        log = logging.getLogger("DECameraClientLib")
        log.setLevel(level)
        log.info("Log level set to %s", level)
        return

    def __str__(self):
        return f"Client(host={self.host}, port={self.port}, camera={self.camera})"

    def _ipython_key_completions_(self):
        return self.list_properties()

    def _repr_html_(self):
        table = f"""
		<table>
			<tr>
				<th>Host</th>
				<th>Port</th>
				<th>Camera</th>
			</tr>
			<tr>
				<td>{self.host}</td>
				<td>{self.port}</td>
				<td>{self.camera}</td>
			</tr>
		</table>
        <details>
            <summary>Current Info</summary>
            <pre>
                {self.get_current_info()}
            </pre>
        </details>
        """
        return table

    def gui(self):
        from IPython.display import display

        display(self)

    def __setitem__(self, key, value):
        self.set_property(key, value)

    def __getitem__(self, key):
        return self.get_property(key)

    def get_current_info(self):
        prop_list = self.list_properties()
        values = self.get_properties(prop_list)
        text = ""
        for p, v in zip(prop_list, values):
            text += f"{p}: {v} \n"
        return text

    def _initialize_attributes(self):
        all_properties = self.list_properties()
        collections = [p.split(" - ")[0] for p in all_properties if " - " in p]
        unique_collections = np.unique(collections)
        for collection in unique_collections:
            stripped = collection.lower().strip().replace(" ", "_")
            props = [p for p in all_properties if collection + " -" in p]
            setattr(
                self,
                stripped,
                PropertyCollection(client=self, name=collection, properties=props),
            )

    def connect(self, host: str = "127.0.0.1", port: int = 13240, read_only=None):
        """Connect to DE-Server

        Parameters
        ----------
        host : str, optional
            The host to connect to, by default "127.0.0.1" for local connection
        port : int, optional
            The port to connect to, by default 13240
        read_only : bool, optional (deprecated for command version >= 17)
            If True, the client will be in read-only mode, by default False
            For command version >= 17, the read_only parameter is ignored and
            the client will query the server to determine whether it should be
            read-only or read-write.
        """
        if logLevel == logging.DEBUG:
            log.debug("Connecting to server: %s", host)

        self.socket = socket.socket(
            socket.AF_INET, socket.SOCK_STREAM
        )  # Create a socket (SOCK_STREAM means a TCP socket)
        self.socket.connect(
            (host, port)
        )  # Connect to server reading port for sending data
        self.socket.setblocking(False)
        self.socket.settimeout(2)

        command = self._addSingleCommand(self.LIST_CAMERAS, None)
        response = self._sendCommand(command)
        if response != False:
            self.camera = self.__getParameters(response.acknowledge[0])[0]

        if logLevel == logging.DEBUG:
            log.debug("Camera: %s", self.camera)

        self.connected = True
        self.host = host
        self.port = port
        log.info("Connected to server: %s, port: %d", host, port)

        server_version = self.GetProperty("Server Software Version")
        server_version = re.findall(r"\d+", server_version)

        version = [int(part) for part in server_version[:4]]
        temp = version[2] + version[1] * 1000 + version[0] * 1000000
        if temp >= 2008003 and version[3] >= 12436:
            ## version 2.8.3 build 12436+
            self.commandVersion = 17
        elif temp >= 2008000 and version[3] >= 12073:
            ## version 2.8.0 build 12073+ — virtual image buffer support (SDK 5.3.0)
            self.commandVersion = 16
        elif (temp >= 2007005 and version[3] < 11274) or temp >= 2008000:
            ## version after 2.8.0 (older builds)
            self.commandVersion = 15
        elif temp >= 2007004:
            ## version after 2.7.4
            if version[3] < 10590:
                self.commandVersion = 12
            else:
                self.commandVersion = 13
        elif temp >= 2007003:
            ## version after 2.7.3
            self.commandVersion = 11
        elif temp >= 2007002:
            ## version after 2.7.2
            self.commandVersion = 10
        elif temp >= 2005025:
            ##version after 2.5.25
            self.commandVersion = 4
        elif temp >= 2001017:
            ## version after 2.1.17
            self.commandVersion = 3
        else:
            self.commandVersion = commandVersion

        if self.commandVersion >= 12 and self.commandVersion < 17:
            if read_only is None:
                read_only = False
            self.set_client_read_only(read_only)
        elif self.commandVersion >= 17:
            if read_only is not None:
                log.warning(
                    "The `read_only` argument to `connect()` is ignored for servers "
                    "with command version >= 17 (DE-MC version >= 2.8.3.12436). "
                    "The client now determines read-only status automatically."
                )
            self.get_client_read_only()

        self.SelectImageTransferMode()
        self.socket.setsockopt(
            socket.IPPROTO_TCP, socket.TCP_NODELAY, self.tcp_no_delay
        )

        log.info(f"Command Version: {self.commandVersion}")
        self._initialize_attributes()
        self.update_scan_size()
        self.update_image_size()
        self.update_feature_hw_binning()
        self.virtual_masks = []
        for i in range(4):
            self.virtual_masks.append(VirtualMask(client=self, index=i))

    def set_client_read_only(self, read_only):
        self.read_only = read_only
        command = self._addSingleCommand(
            self.SET_CLIENT_READ_ONLY_DEPRECATED, None, [read_only]
        )
        response = self._sendCommand(command)
        return response

    def get_client_read_only(self):
        command = self._addSingleCommand(self.GET_CLIENT_READ_ONLY, None)
        response = self._sendCommand(command)
        if response != False:
            self.read_only = self.__getParameters(response.acknowledge[0])[0]
        return response

    def update_scan_size(self):
        self.scan_sizex = self["Scan - Size X"]
        self.scan_sizey = self["Scan - Size Y"]

    def update_image_size(self):
        self.image_sizex = self["Image Size X (pixels)"]
        self.image_sizey = self["Image Size Y (pixels)"]

    def update_feature_hw_binning(self):
        self.feature_hw_binning = self["Feature - Hardware Binning"]

    def disconnect(self):
        """
        Disconnects from the server.
        Closes the memory-mapped file (mmf) if it is open.
        Closes the socket connection if it is open.
        Sets the 'connected' flag to False.
        """
        if self.mmf != 0:
            self.mmf.close()

        if self.connected:
            self.socket.close()
            self.socket.close()
            self.connected = False
            log.info("Disconnected.")

    def list_cameras(self) -> List[str]:
        """
        Deprecated function.
        List the available cameras on the server.
        """
        log.warning("list_cameras is deprecated.")

        return [self.camera]

    def get_virtual_mask(self, index):
        mask_name = f"virtual_mask{index}"
        a = Attributes()
        a.windowWidth = self["Image Size X (pixels)"]
        a.windowHeight = self["Image Size Y (pixels)"]
        (
            res,
            _,
            _,
            _,
        ) = self.get_result(mask_name, DataType.DE8u, attributes=a)
        return res

    def get_current_camera(self) -> str:
        """
        Get the current camera on the server.
        """
        if self.camera == "":
            return "No current camera"
        else:
            return self.camera

    @write_only
    def set_current_camera(self, camera_name: str = None):
        """
        Deprecated function.
        Set the current camera on the server.
        """
        log.warning("set_current_camera is deprecated.")

        return True

    def list_properties(self, options=None, search=None):
        """
        Get a list of property names from the camera on DE-Server

        Parameters
        ----------
        options : list, optional
            Options to pass to the server, by default None
        """
        available_properties = self.__getStrings(self.LIST_PROPERTIES, options)
        if available_properties != False:
            self.available_properties = available_properties

        if logLevel == logging.DEBUG:
            log.debug("Available camera properties: %s", available_properties)
        if search is not None:
            available_properties = [p for p in available_properties if search in p]
        return available_properties

    def list_registers(self, options=None, search=None):
        """
        Get a list of register names from the camera on DE-Server
        for each register, it contains attributes: name of the register, address, Read only, value of the register

        Parameters
        ----------
        options : list, optional
            Options to pass to the server, by default None
        """
        available_registers = self.__getStrings(self.LIST_REGISTERS, options)
        if available_registers != False:
            self.available_registers = available_registers

        if logLevel == logging.DEBUG:
            log.debug("Available camera registers: %s", available_registers)
        if search is not None:
            available_registers = [p for p in available_registers if search in p]
        return available_registers

    @deprecated_argument(
        name="propertyName", since="5.2.0", alternative="property_name"
    )
    def get_property_spec(self, property_name: str):
        """
        Get a list of allowed values for a property of the camera on DE-Server
        Deprecated since DE-MC 2.7.4

        Parameters
        ----------
        property_name : str
            The name of the property to get the allowed values for
        """
        command = self._addSingleCommand(
            self.GET_ALLOWABLE_VALUES_DEPRECATED, property_name
        )
        response = self._sendCommand(command)
        if not response:
            return None

        values = self.__getParameters(response.acknowledge[0])

        prop_spec = PropertySpec()
        prop_spec.dataType = values[0]
        prop_spec.valueType = values[1]
        prop_spec.category = values[-3]
        prop_spec.options = list(values[2:-3])
        prop_spec.defaultValue = str(values[-2])
        prop_spec.currentValue = str(values[-1])

        optionsLength = len(prop_spec.options)

        if prop_spec.valueType == "Range":
            if optionsLength == 2:
                rangeString = ""
                for i in range(optionsLength):
                    if prop_spec.dataType == "Integer":
                        rangeString += str(int(prop_spec.options[i]))
                    else:
                        rangeString += str(prop_spec.options[i])
                    if i == 0:
                        rangeString += str(" - ")

                prop_spec.options.append(rangeString)
        empty_string_index = None
        if prop_spec.valueType == "Set":
            for i in range(optionsLength):
                if prop_spec.defaultValue == prop_spec.options[i]:
                    if prop_spec.defaultValue != "":
                        prop_spec.options[i] = prop_spec.defaultValue + str("*")
                    else:
                        empty_string_index = i
            if prop_spec.defaultValue == "" and empty_string_index is not None:
                prop_spec.options.pop(empty_string_index)

        if "allow_all" in prop_spec.valueType:
            prop_spec.options = ""
        elif prop_spec.dataType == "String":
            prop_spec.options = str(list(map(lambda a: str(a), prop_spec.options)))[
                1:-1
            ]
        else:
            prop_spec.options = str(prop_spec.options)[1:-1]
        return prop_spec

    @deprecated_argument(
        name="propertyName", since="5.2.0", alternative="property_name"
    )
    def get_property_specifications(self, property_name):
        """
        Get the specifications for a property of the camera on DE-Server
        Only supported for DE-MC version 2.7.5 and above

        Parameters
        ----------
        property_name : str
            The name of the property to get the specifications for
        """
        if self.commandVersion < 13:
            log.error(
                "get_property_specifications is only supported for server version 2.7.5 and above."
            )
            return None

        command = self._addSingleCommand(
            self.GET_PROPERTY_SPECIFICATIONS, property_name
        )
        response = self._sendCommand(command)
        if response == False:
            return None

        values = self.__getParameters(response.acknowledge[0])

        if not values or len(values) == 0:
            log.error(
                f"get_property_specifications({property_name}) failed, parameter size not matched."
            )
            return None

        prop_spec = PropertySpecifications()

        param_id = 0
        data_type = values[param_id]
        param_id += 1
        if data_type == "String":
            prop_spec.prop_type = PropertyType.String
        elif data_type == "Float":
            prop_spec.prop_type = PropertyType.Float
        elif data_type == "Integer":
            prop_spec.prop_type = PropertyType.Integer
        else:
            log.error(
                f"get_property_specifications({property_name}) failed, property type not matched."
            )
            return None

        prop_allowable_type = values[param_id]
        param_id += 1

        if prop_allowable_type == "Range":
            prop_spec.prop_allowable_type = PropertyAllowableType.Range
            if prop_spec.prop_type in (PropertyType.Float, PropertyType.Integer):
                prop_spec.min_value = values[param_id]
                param_id += 1
                prop_spec.max_value = values[param_id]
                param_id += 1
            else:
                log.error(
                    f"get_property_specifications({property_name}) failed, cannot read the min/max value."
                )
                return None
        elif prop_allowable_type == "Set":
            prop_spec.prop_allowable_type = PropertyAllowableType.Set
            prop_spec.values = list(values[param_id:-4])
        elif prop_allowable_type == "AllowAll":
            prop_spec.prop_allowable_type = PropertyAllowableType.AllowAll
        else:
            log.error(
                f"get_property_specifications({property_name}) failed, unknown allowable type."
            )
            return None

        prop_spec.category = values[-4]
        prop_spec.default_value = values[-3]
        prop_spec.current_value = values[-2]
        prop_spec.read_only = values[-1]

        return prop_spec

    @deprecated_argument(
        name="propertyName", since="5.2.0", alternative="property_name"
    )
    def get_property(self, property_name: str):
        """
        Get the value of a property of the camera on DE-Server

        Parameters
        ----------
        property_name : str
            The name of the property to get the value of
        """
        t0 = self.GetTime()
        ret = False

        if property_name is not None:
            command = self._addSingleCommand(self.GET_PROPERTY, property_name)
            response = self._sendCommand(command)
            if response != False:
                values = self.__getParameters(response.acknowledge[0])
                if type(values) is list:
                    if len(values) > 0:
                        ret = values[0]  # always return the first value
                    else:
                        ret = values

                if logLevel == logging.DEBUG:
                    log.debug(
                        "GetProperty: %s = %s, completed in %.1f ms",
                        property_name,
                        values,
                        (self.GetTime() - t0) * 1000,
                    )

        return ret

    def get_register(self, register_name: str):
        """
        Get the value of a register of the camera on DE-Server

        Parameters
        ----------
        register_name : str
            The name of the register to get the value of
        """
        t0 = self.GetTime()
        ret = False

        if register_name is not None:
            command = self._addSingleCommand(self.GET_REGISTER, register_name)
            response = self._sendCommand(command)
            if response != False:
                values = self.__getParameters(response.acknowledge[0])
                if type(values) is list:
                    if len(values) > 0:
                        ret = values[0]  # always return the first value
                    else:
                        ret = values

                if logLevel == logging.DEBUG:
                    log.debug(
                        "GetRegister: %s = %s, completed in %.1f ms",
                        register_name,
                        values,
                        (self.GetTime() - t0) * 1000,
                    )

        return ret

    def get_server_version(self):
        """
        Get the server software version
        """
        server_version = self.GetProperty("Server Software Version")
        server_version = re.findall(r"\d+", server_version)

        ver = [int(part) for part in server_version[:4]]
        res = ver[2] + ver[1] * 1000 + ver[0] * 1000000
        return res

    def get_properties(self, names=None):
        if names is None:
            names = self.list_properties()
        return [self.get_property(p) for p in names]

    @property
    def acquiring(self):
        """Check if the camera is currently acquiring images. (bool)"""
        return self["Acquisition Status"] == "Acquiring"

    @write_only
    def set_property(self, name: str, value):
        """
        Set the value of a property of the camera on DE-Server

        Parameters
        ----------
        name : str
            The name of the property to set the value of
        value : any
            The value to set the property to
        """
        if isinstance(value, bool):
            if value:
                value = "On"
            else:
                value = "Off"

        t0 = self.GetTime()
        ret = False

        if name is not None and value is not None:
            command = self._addSingleCommand(self.SET_PROPERTY, name, [value])
            response = self._sendCommand(command)
            if response != False:
                ret = response.acknowledge[0].error != True
                self.refreshProperties = True

        if logLevel == logging.DEBUG:
            log.debug(
                "SetProperty: %s = %s, completed in %.1f ms",
                name,
                value,
                (self.GetTime() - t0) * 1000,
            )

        return ret

    @write_only
    @deprecated_argument(
        name="changedProperties", since="5.2.0", alternative="changed_properties"
    )
    def set_property_and_get_changed_properties(self, name, value, changed_properties):
        """
        Set the value of a property of the camera on DE-Server and get all
        the changed properties.  This is useful for testing and determining how certain
        properties affect others.

        Parameters
        ----------
        name : str
            The name of the property to set the value of
        value : any
            The value to set the property to
        changed_properties : list
            List of properties that have changed
        """

        t0 = self.GetTime()
        ret = False

        if name is not None and value is not None:
            command = self._addSingleCommand(
                self.SET_PROPERTY_AND_GET_CHANGED_PROPERTIES, name, [value]
            )
            response = self._sendCommand(command)
            if response != False:
                ret = response.acknowledge[0].error != True
                self.refreshProperties = True

            if ret:
                ret = self.ParseChangedProperties(changed_properties, response)
        if logLevel == logging.DEBUG:
            log.debug(
                "SetProperty: %s = %s, completed in %.1f ms",
                name,
                value,
                (self.GetTime() - t0) * 1000,
            )

        return ret

    @write_only
    def set_register(self, name: str, value):
        """
        Set the value of a register of the camera on DE-Server

        Parameters
        ----------
        name : str
            The name of the register to set the value of
        value : any
            The value to set the register to
        """

        t0 = self.GetTime()
        ret = False

        if name is not None and value is not None:
            command = self._addSingleCommand(self.SET_REGISTER, name, [value])
            response = self._sendCommand(command)
            if response != False:
                ret = response.acknowledge[0].error != True
                self.refreshProperties = True

        if logLevel == logging.DEBUG:
            log.debug(
                "SetRegister: %s = %s, completed in %.1f ms",
                name,
                value,
                (self.GetTime() - t0) * 1000,
            )

        return ret

    @write_only
    def set_engineering_mode(self, enable, password):
        """
        Set the engineering mode of the camera on DE-Server. Mostly for internal testing.

        Parameters
        ----------
        enable : bool
            Enable or disable engineering mode
        password : str
            The password to enable engineering mode
        """
        ret = False

        command = self._addSingleCommand(self.SET_ENG_MODE, None, [enable, password])
        response = self._sendCommand(command)
        if response != False:
            ret = response.acknowledge[0].error != True
            self.refreshProperties = True
        return ret

    @write_only
    def setEngModeAndGetChangedProperties(self, enable, password, changedProperties):

        ret = False

        command = self._addSingleCommand(
            self.SET_ENG_MODE_GET_CHANGED_PROPERTIES, None, [enable, password]
        )
        response = self._sendCommand(command)
        if response != False:
            ret = response.acknowledge[0].error != True
            self.refreshProperties = True

        if ret:
            ret = self.ParseChangedProperties(changedProperties, response)

        return ret

    @write_only
    @deprecated_argument(name="offsetX", since="5.2.0", alternative="offset_x")
    @deprecated_argument(name="offsetY", since="5.2.0", alternative="offset_y")
    @deprecated_argument(name="sizeX", since="5.2.0", alternative="size_x")
    @deprecated_argument(name="sizeY", since="5.2.0", alternative="size_y")
    def set_hw_roi(self, offset_x: int, offset_y: int, size_x: int, size_y: int):
        """
        Set the hardware region of interest (ROI) of the camera on DE-Server.

        Parameters
        ----------
        offset_x : int
            The x offset of the ROI
        offset_y : int
            The y offset of the ROI
        size_x : int
            The width of the ROI
        size_y : int
            The height of the ROI
        """

        t0 = self.GetTime()
        ret = False

        command = self._addSingleCommand(
            self.SET_HW_ROI, None, [offset_x, offset_y, size_x, size_y]
        )
        response = self._sendCommand(command)
        if response != False:
            ret = response.acknowledge[0].error != True
            self.refreshProperties = True

        if logLevel == logging.DEBUG:
            log.debug(
                "SetHwRoi: (%i,%i,%i,%i) , completed in %.1f ms",
                offset_x,
                offset_y,
                size_x,
                size_y,
                (self.GetTime() - t0) * 1000,
            )

        return ret

    @write_only
    @deprecated_argument(name="sizeX", since="5.2.0", alternative="size_x")
    @deprecated_argument(name="sizeY", since="5.2.0", alternative="size_y")
    def SetScanSize(self, size_x, size_y):
        """
        Set the scan size of the camera on DE-Server.
        """

        t0 = self.GetTime()
        ret = False

        command = self._addSingleCommand(self.SET_SCAN_SIZE, None, [size_x, size_y])
        response = self._sendCommand(command)
        if response != False:
            ret = response.acknowledge[0].error != True
            self.refreshProperties = True

        if logLevel == logging.DEBUG:
            log.debug(
                "SetScanSize: (%i,%i) , completed in %.1f ms",
                size_x,
                size_y,
                (self.GetTime() - t0) * 1000,
            )

        return ret

    @write_only
    @deprecated_argument(name="sizeX", since="5.2.0", alternative="size_x")
    @deprecated_argument(name="sizeY", since="5.2.0", alternative="size_y")
    @deprecated_argument(
        name="changedProperties", since="5.2.0", alternative="changed_properties"
    )
    def SetScanSizeAndGetChangedProperties(self, size_x, size_y, changed_properties):
        t0 = self.GetTime()
        ret = False

        command = self._addSingleCommand(
            self.SET_SCAN_SIZE_AND_GET_CHANGED_PROPERTIES, None, [size_x, size_y]
        )
        response = self._sendCommand(command)
        if response != False:
            ret = response.acknowledge[0].error != True
            self.refreshProperties = True

        if ret:
            ret = self.ParseChangedProperties(changed_properties, response)

        if logLevel == logging.DEBUG:
            log.debug(
                "SetScanSize: (%i,%i) , completed in %.1f ms",
                size_x,
                size_y,
                (self.GetTime() - t0) * 1000,
            )

        return ret

    @write_only
    def SetScanROI(self, enable, offsetX, offsetY, sizeX, sizeY):
        t0 = self.GetTime()
        ret = False

        command = self._addSingleCommand(
            self.SET_SCAN_ROI, None, [enable, offsetX, offsetY, sizeX, sizeY]
        )
        response = self._sendCommand(command)
        if response != False:
            ret = response.acknowledge[0].error != True
            self.refreshProperties = True

        if logLevel == logging.DEBUG:
            log.debug(
                "SetScanROI: (%i,%i,%i,%i) , completed in %.1f ms",
                offsetX,
                offsetY,
                sizeX,
                sizeY,
                (self.GetTime() - t0) * 1000,
            )

        return ret

    @write_only
    def SetScanROIAndGetChangedProperties(
        self, enable, offsetX, offsetY, sizeX, sizeY, changedProperties
    ):

        t0 = self.GetTime()
        ret = False

        command = self._addSingleCommand(
            self.SET_SCAN_ROI__AND_GET_CHANGED_PROPERTIES,
            None,
            [enable, offsetX, offsetY, sizeX, sizeY],
        )
        response = self._sendCommand(command)
        if response != False:
            ret = response.acknowledge[0].error != True
            self.refreshProperties = True

        if ret:
            ret = self.ParseChangedProperties(changedProperties, response)

        if logLevel == logging.DEBUG:
            log.debug(
                "SetScanROI: (%i,%i,%i,%i) , completed in %.1f ms",
                offsetX,
                offsetY,
                sizeX,
                sizeY,
                (self.GetTime() - t0) * 1000,
            )

        return ret

    @write_only
    def set_hw_roi_and_get_changed_properties(
        self, offsetX: int, offsetY: int, sizeX: int, sizeY: int, changedProperties
    ):
        """
        Set the hardware region of interest (ROI) of the camera on DE-Server and get all
        the changed properties.  This is useful for testing and determining how certain
        properties affect others.

        Parameters
        ----------
        offsetX : int
            The x offset of the ROI
        offsetY : int
            The y offset of the ROI
        sizeX : int
            The width of the ROI
        sizeY : int
            The height of the ROI
        changedProperties : list
            List of properties that have changed
        """

        t0 = self.GetTime()
        ret = False

        command = self._addSingleCommand(
            self.SET_HW_ROI_AND_GET_CHANGED_PROPERTIES,
            None,
            [offsetX, offsetY, sizeX, sizeY],
        )
        response = self._sendCommand(command)
        if response != False:
            ret = response.acknowledge[0].error != True
            self.refreshProperties = True

        if ret:
            ret = self.ParseChangedProperties(changedProperties, response)

        if logLevel == logging.DEBUG:
            log.debug(
                "SetHwRoi: (%i,%i,%i,%i) , completed in %.1f ms",
                offsetX,
                offsetY,
                sizeX,
                sizeY,
                (self.GetTime() - t0) * 1000,
            )

        return ret

    @write_only
    def set_sw_roi(self, offsetX: int, offsetY: int, sizeX: int, sizeY: int):
        """
        Set the software region of interest (ROI) of the camera on DE-Server.

        Parameters
        ----------
        offsetX : int
            The x offset of the ROI
        offsetY : int
            The y offset of the ROI
        sizeX : int
            The width of the ROI
        sizeY : int
            The height of the ROI
        """

        t0 = self.GetTime()
        ret = False

        command = self._addSingleCommand(
            self.SET_SW_ROI, None, [offsetX, offsetY, sizeX, sizeY]
        )
        response = self._sendCommand(command)
        if response != False:
            ret = response.acknowledge[0].error != True
            self.refreshProperties = True

        if logLevel == logging.DEBUG:
            log.debug(
                "SetSwRoi: (%i,%i,%i,%i) , completed in %.1f ms",
                offsetX,
                offsetY,
                sizeX,
                sizeY,
                (self.GetTime() - t0) * 1000,
            )

        return ret

    @write_only
    @deprecated_argument(name="binX", since="5.2.0", alternative="bin_x")
    @deprecated_argument(name="binY", since="5.2.0", alternative="bin_y")
    @deprecated_argument(name="useHW", since="5.2.0", alternative="use_hw")
    def set_binning(self, bin_x, bin_y, use_hw=True):
        """
        Set the binning of the camera on DE-Server. If useHW is True, the binning will
        use hardware binning. If useHW is False, the binning will use software binning only.

        Note
        ----
            In almost all cases useHW should be True.  HW binning usually speeds up the camera and
            reduces the amount of data sent to the server.  It also spreads the dose over a larger number
            of pixels which reduces the local dose/damage for each pixel.

        Parameters
        ----------
        bin_x : int
            The binning in the x direction
        bin_y : int
            The binning in the y direction
        use_hw : bool
            If True, use hardware binning and software binning. If False, use software binning only.
        """
        retval = True
        if commandVersion < 10:
            retval = self.SetProperty(
                "Binning Mode", "Hardware and Software" if use_hw else "Software Only"
            )
            retval &= self.SetProperty("Binning X", bin_x)
            retval &= self.SetProperty("Binning Y", bin_y)
        else:
            if commandVersion >= 13:
                retval = self.SetProperty("Server Normalize Properties", "Off")

            hw_bin_x = 1
            hw_bin_y = 1

            if self.feature_hw_binning == "On":
                retval &= self.SetProperty(
                    "Hardware Binning X", 2 if bin_x >= 2 and use_hw else 1
                )
                retval &= self.SetProperty(
                    "Hardware Binning Y", 2 if bin_y >= 2 and use_hw else 1
                )

                prop_hw_bin_x = self.GetProperty("Hardware Binning X")
                prop_hw_bin_y = self.GetProperty("Hardware Binning Y")

                if prop_hw_bin_x is not False:
                    hw_bin_x = int(prop_hw_bin_x)

                if prop_hw_bin_y is not False:
                    hw_bin_y = int(prop_hw_bin_y)

            retval &= self.SetProperty("Binning X", bin_x / hw_bin_x)
            retval &= self.SetProperty("Binning Y", bin_y / hw_bin_y)

            if commandVersion >= 13:
                retval &= self.SetProperty("Server Normalize Properties", "On")

        return retval

    @write_only
    def set_sw_roi_and_get_changed_properties(
        self, offsetX, offsetY, sizeX, sizeY, changedProperties
    ):
        """
        Set the software region of interest (ROI) of the camera on DE-Server and get all of
        the changed properties.  This is useful for testing and determining how certain
        properties affect others.

        Parameters
        ----------
        offsetX : int
            The x offset of the ROI
        offsetY : int
            The y offset of the ROI
        sizeX : int
            The width of the ROI
        sizeY : int
            The height of the ROI
        changedProperties : list
            List of properties that have changed
        """

        t0 = self.GetTime()
        ret = False

        command = self._addSingleCommand(
            self.SET_SW_ROI_AND_GET_CHANGED_PROPERTIES,
            None,
            [offsetX, offsetY, sizeX, sizeY],
        )
        response = self._sendCommand(command)
        if response != False:
            ret = response.acknowledge[0].error != True
            self.refreshProperties = True

        if ret:
            ret = self.ParseChangedProperties(changedProperties, response)

        if logLevel == logging.DEBUG:
            log.debug(
                "SetSWRoi: (%i,%i,%i,%i) , completed in %.1f ms",
                offsetX,
                offsetY,
                sizeX,
                sizeY,
                (self.GetTime() - t0) * 1000,
            )

        return ret

    @write_only
    def set_adaptive_roi(
        self, size_x: int, size_y: int, offset_x: int = None, offset_y: int = None
    ):
        """
        Automatically choose the proper HW ROI and set SW ROI of the camera on DE-Server.

        If offset_x and offset_y are not provided, they will be centered on the camera.

        Parameters
        ----------
        size_x : int
            The width of the ROI
        size_y : int
            The height of the ROI
        offset_x : int
            The x offset of the ROI. If None, the ROI will be centered on the camera.
        offset_y : int
            The y offset of the ROI. If None, the ROI will be centered on the camera.
        """
        if offset_x is None:
            offset_x = self.get_property("Sensor Size X (pixels)") // 2 - size_x // 2
        if offset_y is None:
            offset_y = self.get_property("Sensor Size Y (pixels)") // 2 - size_y // 2

        t0 = self.GetTime()
        ret = False

        command = self._addSingleCommand(
            self.SET_ADAPTIVE_ROI, None, [offset_x, offset_y, size_x, size_y]
        )
        response = self._sendCommand(command)
        if response != False:
            ret = response.acknowledge[0].error != True
            self.refreshProperties = True

        if logLevel == logging.DEBUG:
            log.debug(
                "SetAdaptiveROI: (%i,%i,%i,%i) , completed in %.1f ms",
                offset_x,
                offset_y,
                size_x,
                size_y,
                (self.GetTime() - t0) * 1000,
            )

        return ret

    @write_only
    def set_adaptive_roi_and_get_changed_properties(
        self, offsetX, offsetY, sizeX, sizeY, changedProperties, timeoutMsec=5000
    ):
        """
        Automatically choose the proper HW ROI and set SW ROI of the camera on DE-Server and get all of
        the changed properties.  This is useful for testing and determining how certain
        properties affect others.

        Parameters
        ----------
        offsetX : int
            The x offset of the ROI
        offsetY : int
            The y offset of the ROI
        sizeX : int
            The width of the ROI
        sizeY : int
            The height of the ROI
        changedProperties : list
            List of properties that have changed
        """

        t0 = self.GetTime()
        ret = False

        command = self._addSingleCommand(
            self.SET_ADAPTIVE_ROI_AND_GET_CHANGED_PROPERTIES,
            None,
            [offsetX, offsetY, sizeX, sizeY],
        )
        response = self._sendCommand(command)
        if response != False:
            ret = response.acknowledge[0].error != True
            self.refreshProperties = True

        if ret:
            ret = self.ParseChangedProperties(changedProperties, response)

        if logLevel == logging.DEBUG:
            log.debug(
                "SetAdaptiveROI: (%i,%i,%i,%i) , completed in %.1f ms",
                offsetX,
                offsetY,
                sizeX,
                sizeY,
                (self.GetTime() - t0) * 1000,
            )

        return ret

    def current_movie_buffer(self):
        movieBufferInfo = self.GetMovieBufferInfo()
        if movieBufferInfo.imageDataType == DataType.DE8u:
            imageType = numpy.uint8
        elif movieBufferInfo.imageDataType == DataType.DE16u:
            imageType = numpy.uint16
        elif movieBufferInfo.imageDataType == DataType.DE32f:
            imageType = numpy.float32

            ## Allocate movie buffers
        totalBytes = movieBufferInfo.headerBytes + movieBufferInfo.imageBufferBytes
        buffer = bytearray(totalBytes)
        return movieBufferInfo, buffer, totalBytes, imageType

    @write_only
    @deprecated_argument(
        name="numberOfAcquisitions", since="5.2.0", alternative="number_of_acquisitions"
    )
    @deprecated_argument(
        name="requestMovieBuffer", since="5.2.0", alternative="request_movie_buffer"
    )
    def start_acquisition(
        self,
        number_of_acquisitions: int = 1,
        request_movie_buffer: bool = False,
        update: bool = True,
        queue_virtual_buffers: "bool | list[bool]" = False,
    ):
        """
        Start acquiring images. Make sure all of the properties are set to the desired values.

        Parameters
        ----------
        number_of_acquisitions : int, optional
            The number of acquisitions to repeat, by default 1
        request_movie_buffer : bool, optional
            Request a movie buffer, by default False.  If True, the movie buffer will be returned
            with all of the frames.
        queue_virtual_buffers : bool or list[bool], optional
            Controls which virtual detector buffers (0–4) are queued during acquisition.
            - ``False`` (default): no virtual buffers are queued.
            - ``True``: all 5 virtual buffers are queued.
            - ``list[bool]``: a list of exactly 5 booleans; each element enables/disables
              the corresponding virtual buffer (index 0–4).
            Requires SDK >= 5.3.0 (server commandVer >= 16).

        Raises
        ------
        ValueError
            If ``queue_virtual_buffers`` is a list whose length is not exactly 5.
        """

        start_time = self.GetTime()
        step_time = self.GetTime()

        if update:
            self.update_scan_size()
            self.update_image_size()

        if self.refreshProperties:
            self.roi_x = self.GetProperty("Crop Size X")
            self.roi_y = self.GetProperty("Crop Size Y")
            self.binning_x = self.GetProperty("Binning X")
            self.binning_y = self.GetProperty("Binning Y")
            self.width = self.GetProperty("Image Size X (pixels)")
            self.height = self.GetProperty("Image Size Y (pixels)")
            self.exposureTime = self.GetProperty("Exposure Time (seconds)")
            self.refreshProperties = False

        if logLevel == logging.DEBUG:
            lapsed = (self.GetTime() - step_time) * 1000
            log.debug(" Prepare Time: %.1f ms", lapsed)
            step_time = self.GetTime()

        if commandVersion < 16:
            vb = []
        elif isinstance(queue_virtual_buffers, bool):
            vb = [queue_virtual_buffers] * 5
        else:
            if len(queue_virtual_buffers) != 5:
                raise ValueError(
                    f"queue_virtual_buffers must be a list of exactly 5 booleans, "
                    f"got {len(queue_virtual_buffers)}."
                )
            vb = list(queue_virtual_buffers)

        if self.width * self.height == 0:
            log.error("  Image size is 0! ")
        else:
            bytesize = 0
            command = self._addSingleCommand(
                self.START_ACQUISITION,
                None,
                [number_of_acquisitions, request_movie_buffer] + vb,
            )

            if logLevel == logging.DEBUG:
                lapsed = (self.GetTime() - step_time) * 1000
                log.debug("   Build Time: %.1f ms", lapsed)
                step_time = self.GetTime()

            started = time.monotonic()
            response = self._sendCommand(command)
            if logLevel == logging.DEBUG:
                lapsed = (self.GetTime() - step_time) * 1000
                log.debug(" Command Time: %.1f ms", lapsed)
                step_time = self.GetTime()

            if response:
                ret = response.acknowledge[0].error != True
                self.refreshProperties = True
                if ret:
                    self.acquisition_started_at = started
                    self.acquisitions_started += 1

        if logLevel == logging.DEBUG:
            lapsed = (self.GetTime() - step_time) * 1000
            log.debug("  Typing Time: %.1f ms", lapsed)
            step_time = self.GetTime()

        if logLevel <= logging.DEBUG:
            lapsed = (self.GetTime() - start_time) * 1000
            log.debug(
                "  Start Time: %.1f ms, ROI:[%d, %d], Binning:[%d, %d], Image size:[%d, %d]",
                lapsed,
                self.roi_x,
                self.roi_y,
                self.binning_x,
                self.binning_y,
                self.width,
                self.height,
            )

    @write_only
    def stop_acquisition(self):
        """
        Stop acquiring images.

        This can be called in the same thread or another thread to stop the current acquisitions.
        This will cause `get_result` calls to return immediately.
        """
        start_time = self.GetTime()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)  # UDP
        sock.sendto(b"PyClientStopAcq", (self.host, self.port))
        respond = sock.recv(32)

        if logLevel == logging.INFO:
            log.info(f"{self.host} {self.port} {respond}")
        if logLevel <= logging.DEBUG:
            lapsed = (self.GetTime() - start_time) * 1000
            log.debug("    Stop Time: %.1f ms", lapsed)

        return b"Stopped" in respond

    @write_only
    def start_manual_movie_saving(self):
        """
        Start saving movie during acquisition.
        """
        start_time = self.GetTime()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)  # UDP
        sock.sendto(b"PyClientManualMovieStart", (self.host, self.port))
        respond = sock.recv(32)
        if logLevel == logging.INFO:
            log.info(f"{self.host} {self.port} {respond}")
        if logLevel <= logging.DEBUG:
            lapsed = (self.GetTime() - start_time) * 1000
            log.debug("    Start saving during acquisition time: %.1f ms", lapsed)

        return b"ManualMovieStart" in respond

    @write_only
    def stop_manual_movie_saving(self):
        """
        Stop saving movie during acquisition.
        """
        start_time = self.GetTime()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)  # UDP
        sock.sendto(b"PyClientManualMovieStop", (self.host, self.port))
        respond = sock.recv(32)
        if logLevel == logging.INFO:
            log.info(f"{self.host} {self.port} {respond}")
        if logLevel <= logging.DEBUG:
            lapsed = (self.GetTime() - start_time) * 1000
            log.debug("    Stop saving during acquisition time: %.1f ms", lapsed)

        return b"ManualMovieStop" in respond

    @write_only
    def start_manual_final_saving(self):
        """
        Start saving movie during acquisition.
        """
        start_time = self.GetTime()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)  # UDP
        sock.sendto(b"PyClientManualFinalStart", (self.host, self.port))
        respond = sock.recv(32)
        if logLevel == logging.INFO:
            log.info(f"{self.host} {self.port} {respond}")
        if logLevel <= logging.DEBUG:
            lapsed = (self.GetTime() - start_time) * 1000
            log.debug("    Start saving during acquisition time: %.1f ms", lapsed)

        return b"ManualFinalStart" in respond

    @write_only
    def stop_manual_final_saving(self):
        """
        Stop saving movie during acquisition.
        """
        start_time = self.GetTime()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)  # UDP
        sock.sendto(b"PyClientManualFinalStop", (self.host, self.port))
        respond = sock.recv(32)
        if logLevel == logging.INFO:
            log.info(f"{self.host} {self.port} {respond}")
        if logLevel <= logging.DEBUG:
            lapsed = (self.GetTime() - start_time) * 1000
            log.debug("    Stop saving during acquisition time: %.1f ms", lapsed)

        return b"ManualFinalStop" in respond

    @write_only
    def set_xy_array(self, positions, width=None, height=None):
        """
        Set the scan array for a set of x,y positions.

        Parameters
        ----------
        positions : np.array
            A list of x,y positions to scan in the form [[x1, y1], [x2, y2], ...]. Each
            position should be an integer. If width and height are not provided, the
            max and min of the positions will be used.

        width : int, optional
            The width of the scan array, by default None. If None, the max of the x positions
            will be used and the scan will cover the full width of the image.

        height : int, optional
            The height of the scan array, by default None. If None, the max of the y positions
            will be used and the scan will cover the full height of the image.
        """
        # first check to see if multiple arrays were passed in:
        new_width = 0
        new_height = 0
        if isinstance(positions, list):
            for i in range(len(positions)):
                pos = positions[i]
                if not isinstance(pos, np.ndarray):
                    log.error("Positions must be a numpy array or list of numpy arrays")
                    return False
                else:
                    if not pos.dtype == np.int32:
                        positions[i] = pos.astype(np.int32)
                    elif pos.ndim != 2 or pos.shape[1] != 2:
                        log.error("Positions must be of shape (N, 2)")
                        return False
                    if width is None:
                        new_width = max(new_width, np.max(pos[:, 0]) + 1)
                    if height is None:
                        new_height = max(new_height, np.max(pos[:, 1]) + 1)
        # For an array handle both 2 and 3d cases...
        elif isinstance(positions, np.ndarray):
            if positions.ndim > 3 or positions.ndim < 2:
                log.error(
                    "Positions must be a 2D array of shape (N, 2) or 3D array of shape (M, N, 2)"
                )
                return False
            elif positions.ndim == 2:
                if positions.shape[1] != 2:
                    log.error("Positions must be of shape (N, 2)")
                    return False
                positions = positions[np.newaxis, :, :]
            elif positions.shape[-1] != 2:
                log.error("Positions must be of shape (M, N, 2)")
                return False
            if positions.dtype != np.int32:
                log.error("Positions must be integers... Casting to int")
                positions = positions.astype(np.int32)
            if width is None:
                new_width = np.max(positions[:, :, 0]) + 1
            if height is None:
                new_height = np.max(positions[:, :, 1]) + 1

        if width is not None:
            new_width = width
        if height is not None:
            new_height = height

        num_positions = []

        for pos in positions:
            num_positions.append(len(pos))

        vals_to_send = [int(new_width), int(new_height)] + num_positions
        print("Vals to send:", vals_to_send)
        command = self._addSingleCommand(self.SET_SCAN_XY_ARRAY, None, vals_to_send)
        try:
            packet = struct.pack("I", command.ByteSize()) + command.SerializeToString()
            self.socket.sendall(packet)
            ret = self.__ReceiveResponseForCommand(command) != False
            log.info(f"response {ret}")
        except socket.error:
            raise socket.error(
                "Error sending x-y scan positions to socket. Is the server running?"
            )

        if ret:
            try:
                # convert to bytes and send
                tic = time.time()
                for pos in positions:
                    x = pos[:, 0].tobytes()
                    y = pos[:, 1].tobytes()
                    self.__sendToSocket(self.socket, x, len(x))
                    self.__sendToSocket(self.socket, y, len(y))
                toc = time.time()
                log.info(f"Time to send {len(positions)} Scan Patterns: {toc-tic} s")
            except socket.error as e:
                log.log(logging.ERROR, "Error sending data to socket: %s", e)
                return False

            ret = self.__ReceiveResponseForCommand(command) != False
            self["Scan - Type"] = "XY Array"
        else:
            log.error(
                f"Error sending x-y scan positions to server."
                f" Acquisition - Status: {self['Acquisition Status']}"
            )
        return ret

    @deprecated_argument(name="frameType", since="5.2.0", alternative="frame_type")
    @deprecated_argument(name="pixelFormat", since="5.2.0", alternative="pixel_format")
    def get_result(
        self,
        frame_type: Union[FrameType, str] = "singleframe_integrated",
        pixel_format: Union[PixelFormat, str] = "AUTO",
        attributes="auto",
        histogram=None,
        **kwargs,
    ) -> Result:
        """
        Get the specified type of frames in the desired pixel format and associated information.

        Parameters
        ----------
        frame_type: FrameType | str
            The type of frame to get. Use the FrameType enum or a string.
            Most common:
                - virtual_image0 (or 1, 2, 3, 4)
                - external_image1 (or 2, 3, 4)
                - sumtotal
                - singleframe_integrated
        pixel_format: PixelFormat | str
            The pixel format to get. Use the PixelFormat enum or a string.
            One of the following:
                - UINT8
                - UINT16
                - FLOAT32
        attributes: Attributes | str | None
            Defines the image to be returned, some members can be updated.
            Some members of this parameter are input only, some are input/output.
        histogram: Histogram | None
            Returns the histogram if desired.
            Some members of this parameter are input only, some are input/output.
        **kwargs: Additional keyword arguments used to create an Attributes Object.
            windowWidth: int
                The width of the window to return.  If 0, the full width will be returned.
            windowHeight: int
                The height of the window to return.  If 0, the full height will be returned.
            centerX: int
                The x center of the window to return.
            centerY: int
                The y center of the window to return.
            zoom: float
                The zoom factor to apply to the image.
            fft: bool
                If True, return the FFT of the image.
            stretchType: int
                The type of stretch to apply to the image.  Only used if commandVersion >= 10.
            manualStretchMin: float
                The minimum value for manual stretch.  Only used if commandVersion >= 10.
            manualStretchMax: float
                The maximum value for manual stretch.  Only used if commandVersion >= 10.
            manualStretchGamma: float
                The gamma value for manual stretch.  Only used if commandVersion >= 10.
            linearStretch: bool
                If True, apply a linear stretch to the image.  Only used if commandVersion <    10.
            outlierPercentage: float
                The percentage of outliers to ignore when stretching the image.

        Note
        ----
        During acquisition, live frames will be returned; after acquisition, the last image will be returned.
        """
        if isinstance(frame_type, str):
            frame_type = getattr(FrameType, frame_type.upper())
        if isinstance(frame_type, str):
            frame_type = getattr(FrameType, frame_type.upper())
        if isinstance(pixel_format, str):
            pixel_format = getattr(PixelFormat, pixel_format)
        elif isinstance(pixel_format, np.dtype):
            pixel_format = PixelFormat.from_numpy_dtype(pixel_format)
        if attributes is None or attributes == "auto":
            attributes = Attributes(**kwargs)

        log.debug("GetResult frameType:%s, pixelFormat:%s", frame_type, pixel_format)
        start_time = self.GetTime()
        step_time = self.GetTime()

        if histogram is None:
            histogram = Histogram()

        image = None

        if logLevel == logging.DEBUG:
            lapsed = (self.GetTime() - step_time) * 1000
            log.debug(" Prepare Time: %.1f ms", lapsed)
            step_time = self.GetTime()

        # Account for different command versions
        params = [
            frame_type.value,
            pixel_format.value,
            attributes.centerX,
            attributes.centerY,
            attributes.zoom,
            attributes.windowWidth,
            attributes.windowHeight,
            attributes.fft,
        ]
        if commandVersion >= 10:
            params.extend(
                [
                    attributes.stretchType,
                    attributes.manualStretchMin,
                    attributes.manualStretchMax,
                    attributes.manualStretchGamma,
                ]
            )
        else:
            params.append(attributes.linearStretch)
        params.append(attributes.outlierPercentage)
        if commandVersion > 2 and commandVersion < 10:
            params.append(attributes.buffered)
        if commandVersion > 3:
            params.append(attributes.timeoutMsec)
        params.extend([histogram.min, histogram.max, histogram.bins])
        if commandVersion >= 15:
            params.extend(
                [
                    attributes.output_binning_x,
                    attributes.output_binning_y,
                    attributes.output_binning_method,
                ]
            )

        bytesize = 0
        command = self._addSingleCommand(self.GET_RESULT, None, params=params)

        if logLevel == logging.DEBUG:
            lapsed = (self.GetTime() - step_time) * 1000
            log.debug("   Build Time: %.1f ms", lapsed)
            step_time = self.GetTime()
        response = self._sendCommand(command)
        if logLevel == logging.DEBUG:
            lapsed = (self.GetTime() - step_time) * 1000
            log.debug(" Command Time: %.1f ms", lapsed)
            step_time = self.GetTime()

        if response:
            values = self.__getParameters(response.acknowledge[0])
            pixel_format = PixelFormat(values[0])

            # bulk-assign simple sequential fields
            attributes_order = [
                "frameWidth",
                "frameHeight",
                "datasetName",
                "acqIndex",
                "acqFinished",
                "imageIndex",
                "frameCount",
                "imageMin",
                "imageMax",
                "imageMean",
                "imageStd",
                "eppix",
                "eps",
                "eppixps",
                "epa2",
                "eppixpf",
            ]
            if commandVersion >= 12:
                attributes_order.extend(
                    [
                        "eppix_incident",
                        "eps_incident",
                        "eppixps_incident",
                        "epa2_incident",
                        "eppixpf_incident",
                        "redSatWarningValue",
                        "orangeSatWarningValue",
                    ]
                )
            if self.commandVersion >= 11:
                attributes_order.append("saturation")
            if self.commandVersion < 10:
                attributes_order.extend(["underExposureRate", "overExposureRate"])
            attributes_order.append("timestamp")
            if self.commandVersion >= 10:
                attributes_order.extend(
                    [
                        "autoStretchMin",
                        "autoStretchMax",
                        "autoStretchGamma",
                    ]
                )
            if self.commandVersion >= 16:
                attributes_order.append("current_scan_pattern_idx")

            # special casting rules
            field_casts = {
                "timestamp": float,
            }

            # assign attributes with optional casting
            for i, field in enumerate(attributes_order):
                val = values[i + 1]
                if field in field_casts:
                    val = field_casts[field](val)
                setattr(attributes, field, val)

            # histogram parsing
            start = 1 + len(attributes_order)
            if histogram is not None and len(values) >= start + histogram.bins:
                histogram.min = values[start]
                histogram.max = values[start + 1]
                idx = start + 2
                if self.commandVersion >= 11:
                    histogram.upperMostLocalMaxima = values[idx]
                    idx += 1
                histogram.data = [values[idx + j] for j in range(histogram.bins)]

            # always update width/height
            self.width = attributes.frameWidth
            self.height = attributes.frameHeight

            recvbyteSizeString = self._recvFromSocket(
                self.socket, 4
            )  # get the first 4 bytes

            imageDataType = pixel_format.to_numpy_dtype()

            if len(recvbyteSizeString) == 4:
                recvbyteSize = struct.unpack(
                    "I", recvbyteSizeString
                )  # interpret as size
                received_string = self._recvFromSocket(
                    self.socket, recvbyteSize[0]
                )  # get the rest
                data_header = pb.DEPacket()
                data_header.ParseFromString(received_string)
                bytesize = data_header.data_header.bytesize

            if self.usingMmf:
                image = numpy.frombuffer(
                    self.mmf,
                    offset=MMF_DATA_HEADER_SIZE,
                    dtype=imageDataType,
                    count=self.width * self.height,
                )
                image.shape = [self.height, self.width]
                bytesize = self.width * self.height * 2
            elif bytesize > 0:
                packet = self._recvFromSocket(self.socket, bytesize)
                if len(packet) == bytesize:
                    image = numpy.frombuffer(packet, imageDataType)
                    bytesize = self.height * self.width * 2
                    image.shape = [self.height, self.width]
                else:
                    log.error(
                        "The size of the image does not match the expected size from "
                        f"The header. Expected: {bytesize}, Received: {len(packet)}"
                    )

            if logLevel == logging.DEBUG:
                elapsed = self.GetTime() - step_time
                log.debug(
                    f"Transfer time: {elapsed * 1000:.1f} ms, "
                    f"{bytesize} bytes, "
                    f"{bytesize * 8 / elapsed / 1024 / 1024:.1f} mbps"
                )
                step_time = self.GetTime()

        if bytesize <= 0:
            log.error("  GetResult failed! An empty image will be returned.")
            image = None

        if logLevel == logging.DEBUG:
            lapsed = (self.GetTime() - step_time) * 1000
            log.debug(f"  Saving Time: {lapsed:.1f} ms", lapsed)

        if image is None:
            log.error("  GetResult failed!")
        else:
            image = image.astype(imageDataType)

        if logLevel <= logging.DEBUG:
            lapsed = (self.GetTime() - start_time) * 1000
            log.debug(
                f"GetResult frameType:{frame_type}, pixelFormat:{pixel_format} "
                f"ROI:[{attributes.frameWidth}, {attributes.frameHeight}] "
                f"Binning:[{attributes.eppix}, {attributes.eps}] "
                f"Return size:[{self.width}, {self.height}], "
                f"datasetName:{attributes.datasetName} "
                f"acqCount:{attributes.acqIndex}, frameCount:{attributes.frameCount} "
                f"min:{attributes.imageMin:.1f} max:{attributes.imageMax:.1f} "
                f"mean:{attributes.imageMean:.1f} std:{attributes.imageStd:.1f} "
                f"{lapsed:.1f} ms"
            )

        return Result(image, pixel_format, attributes, histogram)

    @write_only
    def set_virtual_mask(self, id, w, h, mask):
        """
        Set the virtual mask of the camera on DE-Server.

        Parameters
        ----------
        id : int
            The id of the mask. 0-3
        w : int
            The width of the mask
        h : int
            The height of the mask
        mask : np.ndarray
            The mask to set
        """

        if id < 1 or id > 4:
            raise ValueError("set_virtual_mask The mask id must be between 1 and 4")
        elif w < 0 or h < 0:
            raise ValueError(
                "set_virtual_mask The mask width and height must be greater than 0"
            )
        else:
            command = self._addSingleCommand(self.SET_VIRTUAL_MASK, None, [id, w, h])
            ret = True
            packet = struct.pack("I", command.ByteSize()) + command.SerializeToString()
            self.socket.sendall(packet)

            if ret:
                if mask.dtype != np.uint8:
                    log.warning("Virtual mask must be a numpy array of type uint8")
                    mask = mask.astype(np.uint8)
                mask_bytes = mask.tobytes()
                log.info(f"Sending mask of size {len(mask_bytes)}")
                self.__sendToSocket(self.socket, mask_bytes, len(mask_bytes))

            ret = self.__ReceiveResponseForCommand(command) != False

        return ret

    @write_only
    def setROI(self, offsetX, offsetY, sizeX, sizeY, useHWROI=False):
        """
        Set the region of interest (ROI) of the camera on DE-Server.

        Parameters
        ----------
        offsetX : int
            The x offset of the ROI
        offsetY : int
            The y offset of the ROI
        sizeX : int
            The width of the ROI
        sizeY : int
            The height of the ROI
        """
        if commandVersion < 10:
            retval = self.SetProperty(
                "ROI Mode", "Hardware and Software" if useHWROI else "Software Only"
            )
            retval &= self.SetProperty("ROI Offset X", offsetX)
            retval &= self.SetProperty("ROI Offset Y", offsetY)
            retval &= self.SetProperty("ROI Size X", sizeX)
            retval &= self.SetProperty("ROI Size Y", sizeY)
        elif commandVersion < 13 and useHWROI:
            retval = self.SetHWROI(offsetX, offsetY, sizeX, sizeY)
            propHWOffsetX = self.GetProperty("Hardware ROI Offset X")
            propHWOffsetY = self.GetProperty("Hardware ROI Offset Y")
            propHWBinX = self.GetProperty("Hardware Binning X")
            propHWBinY = self.GetProperty("Hardware Binning Y")
            x = 0
            y = 0
            binX = 1
            binY = 1
            if propHWOffsetX is not False:
                x = int(propHWOffsetX)
            if propHWOffsetY is not False:
                y = int(propHWOffsetY)
            if propHWBinX is not False:
                binX = int(propHWBinX)
            if propHWBinY is not False:
                binY = int(propHWBinY)
            retval &= self.SetSWROI(
                int((offsetX - x) / binX),
                int((offsetY - y) / binY),
                int(sizeX / binX),
                int(sizeY / binY),
            )
        elif useHWROI:
            retval = self.set_adaptive_roi(offsetX, offsetY, sizeX, sizeY)
        else:
            retval = self.SetHWROI(0, 0, 99999, 99999)
            retval &= self.SetSWROI(offsetX, offsetY, sizeX, sizeY)

        return retval

    def get_movie_buffer_info(self, movieBufferInfo=None, timeoutMsec=5000):
        """
        Get the movie buffer information of the camera on DE-Server.

        Parameters
        ----------
        movieBufferInfo : MovieBufferInfo, optional
            The movie buffer information to get, by default None. If None
            a new MovieBufferInfo object will be created.
        timeoutMsec : int, optional
            The timeout in milliseconds, by default 5000"""

        if movieBufferInfo == None:
            movieBufferInfo = MovieBufferInfo()
        command = self._addSingleCommand(self.GET_MOVIE_BUFFER_INFO, None, None)

        response = self._sendCommand(command)

        if response != False:
            values = self.__getParameters(response.acknowledge[0])
            if type(values) is list:
                movieBufferInfo.headerBytes = values[0]
                movieBufferInfo.imageBufferBytes = values[1]
                movieBufferInfo.frameIndexStartPos = values[2]
                movieBufferInfo.imageStartPos = values[3]
                movieBufferInfo.imageW = values[4]
                movieBufferInfo.imageH = values[5]
                movieBufferInfo.framesInBuffer = values[6]
                dataType = values[7]
                movieBufferInfo.imageDataType = DataType(dataType)

        return movieBufferInfo

    def get_gpu_frames(self, peer_devices=()):
        """
        Zero-copy CuPy access to the server's GPU movie buffers (Windows, same computer).

        Call before start_acquisition. The returned GpuFrames holds both movie buffers as
        CuPy arrays (``.buffers``) and the semaphores; iterating it yields each finished
        buffer as ``batch.images`` (cupy float32, images x height x width, on GPU
        ``.device``) and ``batch.info`` (frame, scanX, scanY, valid per image). The buffer
        is released back to the server when the loop advances; the server's processing
        waits while it is held, so close it when done (or use it in a ``with`` block).
        Requires CuPy. See deapi.gpu_frames.

        ``peer_devices``: other GPUs that will work on the frames. They read the buffers
        directly where the driver allows peer access (``.peer_access``), and their current
        streams are synchronized before each release either way.

        Only a process on the server computer can map the buffers; from another computer
        this raises with the server's reason. Against deapi's simulated server this
        returns a SimulatedGpuFrames instead: the same interface, with NumPy batches of the
        simulated dataset and no CuPy needed.
        """
        from deapi.gpu_frames import open_gpu_frames

        return open_gpu_frames(self._attach_gpu_frames(), self, peer_devices)

    def _attach_gpu_frames(self, attach=True):
        """Ask DE-Server to hand its GPU movie buffer handles to this process (or detach).
        Returns what it answered: [control block handle], or ["simulated"] from the fake
        server."""
        command = self._addSingleCommand(
            self.GET_GPU_FRAMES, None, [str(os.getpid()), attach]
        )
        response = self._sendCommand(command)
        if response is False:
            raise RuntimeError("DE-Server did not answer GET_GPU_FRAMES")
        acknowledge = response.acknowledge[0]
        if acknowledge.error:
            raise RuntimeError(
                "DE-Server cannot share its GPU movie buffers with this process: "
                + (acknowledge.error_message or "no reason given")
            )
        values = list(self.__getParameters(acknowledge))
        if attach and not values:
            raise RuntimeError("DE-Server answered GET_GPU_FRAMES without a handle")
        return values

    def get_movie_buffer(
        self, movieBuffer, movieBufferSize, numFrames, timeoutMsec=5000
    ):
        """
        Get the movie buffer of the camera on DE-Server. The movie buffer
        is a series of frames that are stored in memory and can be retrieved as
        a single buffer for faster processing.

        """

        movieBufferStatus = MovieBufferStatus.UNKNOWN
        retval = True

        command = self._addSingleCommand(self.GET_MOVIE_BUFFER, None, [timeoutMsec])
        response = self._sendCommand(command)

        if response != False:
            totalBytes = 0
            status = 0
            values = self.__getParameters(response.acknowledge[0])
            if type(values) is list:
                status = values[0]
                totalBytes = values[1]
                numFrames = values[2]
                movieBufferStatus = MovieBufferStatus(status)
                if movieBufferStatus == MovieBufferStatus.OK:
                    if totalBytes == 0 or movieBufferSize < totalBytes:
                        retval = False
                        log.error(
                            f"Image received did not have the expected size."
                            f"expected: {totalBytes}, received: {movieBufferSize}"
                        )
                    else:
                        log.info(
                            f"reading movie buffer {totalBytes}",
                        )
                        movieBuffer = self._recvFromSocket(self.socket, totalBytes)
                        log.info("Done reading movie buffer")
        else:
            retval = False

        if not retval:
            movieBufferStatus = MovieBufferStatus.FAILED

        return movieBufferStatus, totalBytes, numFrames, movieBuffer

    def get_virtual_image_buffer_info(self) -> VirtualImageInfo:
        """
        Get information about the virtual image buffer from DE-Server.

        Returns the buffer size, dimensions, and data type for the virtual image
        produced by the active virtual detector configuration.

        Returns
        -------
        VirtualImageInfo
            Object containing:
            - ``buffer_size`` : total bytes of one virtual image frame
            - ``width`` : image width in pixels
            - ``height`` : image height in pixels
            - ``data_type`` : :class:`~deapi.DataType` of each pixel
        """
        command = self._addSingleCommand(self.GET_VIRTUAL_IMAGE_INFO, None, None)
        response = self._sendCommand(command)

        info = VirtualImageInfo()
        if response:
            values = self.__getParameters(response.acknowledge[0])
            if isinstance(values, list) and len(values) >= 4:
                info.buffer_size = values[0]
                info.width = values[1]
                info.height = values[2]
                try:
                    info.data_type = DataType(values[3])
                except ValueError:
                    info.data_type = DataType.DEUndef

        return info

    def get_virtual_image_buffer(
        self,
        virtual_image_id: int,
        timeout_msec: int = 5000,
        virtual_image_info: VirtualImageInfo = None,
    ):
        """
        Retrieve a single virtual image frame from the DE-Server virtual image buffer.

        The server queues a virtual image buffer when ``queue_virtual_buffers`` is set
        in :meth:`start_acquisition`.  Call this method after acquisition to pop and
        receive the accumulated virtual image for the requested virtual detector channel.

        Parameters
        ----------
        virtual_image_id : int
            Index of the virtual detector buffer to retrieve (0–4).
        timeout_msec : int, optional
            How long to wait for a frame to become available, in milliseconds.
            Default is 5000.
        virtual_image_info : VirtualImageInfo, optional
            Pre-fetched virtual image metadata (width, height, data type).  If
            ``None`` (default), :meth:`get_virtual_image_buffer_info` is called
            automatically to obtain the shape needed to reshape the raw buffer.

        Returns
        -------
        status : MovieBufferStatus
            Result of the retrieval:
            - ``MovieBufferStatus.OK`` (5) — image data is valid.
            - Other values indicate timeout, failure, or finished state.
        frame_index : int
            The acquisition frame index associated with this virtual image.
        pattern_index : int
            The scan pattern index associated with this virtual image.
        image : numpy.ndarray or None
            2-D array of shape ``(height, width)`` on success, ``None`` otherwise.
        """
        if virtual_image_info is None:
            virtual_image_info = self.get_virtual_image_buffer_info()

        command = self._addSingleCommand(
            self.GET_VIRTUAL_IMAGE, None, [virtual_image_id, timeout_msec]
        )
        response = self._sendCommand(command)

        status = MovieBufferStatus.UNKNOWN
        frame_index = 0
        pattern_index = 0
        image = None

        if response:
            values = self.__getParameters(response.acknowledge[0])
            if isinstance(values, list) and len(values) >= 4:
                status_int = values[0]
                total_bytes = values[1]
                frame_index = values[2]
                pattern_index = values[3]
                try:
                    status = MovieBufferStatus(status_int)
                except ValueError:
                    status = MovieBufferStatus.UNKNOWN

                if status == MovieBufferStatus.OK and total_bytes > 0:
                    raw = self._recvFromSocket(self.socket, total_bytes)
                    dtype = virtual_image_info.to_numpy_dtype()
                    image = numpy.frombuffer(raw, dtype=dtype)
                    if virtual_image_info.width > 0 and virtual_image_info.height > 0:
                        image = image.reshape(
                            (virtual_image_info.height, virtual_image_info.width)
                        )
        else:
            status = MovieBufferStatus.FAILED

        return status, frame_index, pattern_index, image

    def save_image(self, image, fileName, textSize=0):
        t0 = self.GetTime()
        filePath = self.debugImagesFolder + fileName + ".tif"
        try:
            if not os.path.exists(self.debugImagesFolder):
                os.makedirs(self.debugImagesFolder)

            tiff = Image.fromarray(image)
            tiff.save(filePath)
            log.info("Saved %s" % filePath)

            # if textSize > 0:
            #     self.__saveText(image, fileName, textSize)

        except OSError:
            log.error("Failed to save file")

        if logLevel == logging.DEBUG or True:
            log.debug("Save time: %.1f ms", (self.GetTime() - t0) * 1000)

        return filePath

    def print_server_info(self, camera=None):
        """
        Print out the server information
        """
        if camera is None:
            camera = self["Camera Name"]
        print("Time        : " + datetime.now().strftime("%m/%d/%Y, %H:%M:%S"))
        print("Computer    : " + socket.gethostname())
        print("DE-Server   : " + self.GetProperty("Server Software Version"))
        print("CPU         : " + self.GetProperty("Computer CPU Info"))
        print("GPU         : " + self.GetProperty("Computer GPU Info"))
        print("Memory      : " + self.GetProperty("Computer Memory Info"))
        print("Camera Name : " + camera)
        print("Camera S/N  : " + str(self.GetProperty("Camera SN")))
        print("Sensor S/N  : " + str(self.GetProperty("Sensor Module SN")))
        print("Firmware    : " + str(self.GetProperty("Firmware Version")))
        print("Python      : " + sys.version.split("(")[0])
        print("Client      : " + version)
        print("Interrupt   : " + str(self.GetProperty("Interrupt Status")))

    def print_acquisition_info(self):
        """
        Print out the acquisition information
        """
        hwW = self.GetProperty("Hardware ROI Size X")
        hwH = self.GetProperty("Hardware ROI Size Y")
        hwX = self.GetProperty("Hardware ROI Offset X")
        hwY = self.GetProperty("Hardware ROI Offset Y")
        hwBinX = self.GetProperty("Hardware Binning X")
        hwBinY = self.GetProperty("Hardware Binning Y")

        swW = self.GetProperty("Crop Size X")
        swH = self.GetProperty("Crop Size Y")
        swX = self.GetProperty("Crop Offset X")
        swY = self.GetProperty("Crop Offset Y")
        swBinX = self.GetProperty("Binning X")
        swBinY = self.GetProperty("Binning Y")

        print("Test Pattern: " + self.GetProperty("Test Pattern"))
        print("Log Level   : " + self.GetProperty("Log Level"))
        print(
            "Sensor size : "
            + str(self.GetProperty("Sensor Size X (pixels)"))
            + " x "
            + str(self.GetProperty("Sensor Size Y (pixels)"))
        )
        print("HW ROI      : " + str("%d x %d at (%d, %d)" % (hwW, hwH, hwX, hwY)))
        print("HW Binning  : " + "%d x %d" % (hwBinX, hwBinY))
        print("SW ROI      : " + str("%d x %d at (%d, %d)" % (swW, swH, swX, swY)))
        print("SW Binning  : " + "%d x %d" % (swBinX, swBinY))
        print(
            "Image size  : "
            + str(self.GetProperty("Image Size X (pixels)"))
            + " x "
            + str(self.GetProperty("Image Size Y (pixels)"))
        )
        print("Max FPS     : " + str(self.GetProperty("Frames Per Second (Max)")))
        print("FPS         : " + str(self.GetProperty("Frames Per Second")))
        print("Grab Buffers: " + str(self.GetProperty("Grab Buffer Size")))

    def print_saving_info(self):
        """
        Print out the saving information
        """
        sys.stdout.write("Saving      : ")

        if self.GetProperty("Autosave Crude Frames") == "On":
            sys.stdout.write("crude ")
        if self.GetProperty("Autosave Raw Frames") == "On":
            sys.stdout.write("raw ")
        if self.GetProperty("Autosave Single Frames") == "On":
            sys.stdout.write("frames ")
        if self.GetProperty("Autosave Integrating Frames") == "On":
            sys.stdout.write("integrating frames ")
        if self.GetProperty("Autosave Movie") == "On":
            sys.stdout.write("movie(")
            sys.stdout.write(str(self.GetProperty("Autosave Movie - Sum Count")))
            sys.stdout.write(") ")
        if self.GetProperty("Autosave Final Image") == "On":
            sys.stdout.write("final ")

        print("")

    def grab(self, frames=1, dataSetName="", fileName=None):
        """
        Grab specified number of frames and print out stats. Mostly used for testing purposes

        Parameters
        ----------
        frames : int, optional
            The number of frames requested, by default 1
        dataSetName : str, optional
            Data set name to be used, by default ""
        fileName : str, optional
            Save the returned image as a file if provided, by default None
        """
        imageW = self.GetProperty("Image Size X (pixels)")
        imageH = self.GetProperty("Image Size Y (pixels)")
        fps = self.GetProperty("Frames Per Second")

        self.SetProperty("Exposure Time (seconds)", frames / fps)
        expoSec = self.GetProperty("Exposure Time (seconds)")
        maxExpoSec = self.GetProperty("Exposure Time Max (seconds)")
        prevSuffix = self.GetProperty("Autosave Filename Suffix")

        frames = round(expoSec * fps)
        # frames = expoSec * fps

        if dataSetName != "" and dataSetName != None:
            self.SetProperty("Autosave Filename Suffix", dataSetName)
            dataSetName = dataSetName + " "

        if dataSetName != None:
            sys.stdout.write("%s%dx%d fps:%.3f " % (dataSetName, imageW, imageH, fps))
            sys.stdout.flush()

        t0 = self.GetTime()
        self.StartAcquisition(1)

        frameType = FrameType.SUMTOTAL

        pixelFormat = PixelFormat.AUTO
        attributes = Attributes()
        histogram = Histogram()
        image = self.GetResult(frameType, pixelFormat, attributes, histogram)[0]

        duration = self.GetTime() - t0
        measuredFps = self.GetProperty("Measured Frame Rate")
        missedFrames = self.GetProperty("Missed Frames")

        frameCount = self.GetProperty("Number of Frames Processed")
        sys.stdout.write(
            "mfps:%.3f et:%.2fs dur:%.2fs frames:%d/%d %s %s, min:%4.1f max:%4.0f mean:%8.3f std:%8.3f timestamp:%10.6f"
            % (
                measuredFps,
                expoSec,
                duration,
                frameCount,
                frames,
                frameType,
                pixelFormat,
                attributes.imageMin,
                attributes.imageMax,
                attributes.imageMean,
                attributes.imageStd,
                attributes.timestamp,
            )
        )
        sys.stdout.flush()

        if max == 0:
            sys.stdout.write(", empty")

        if missedFrames > 0:
            sys.stdout.write(", missed:%d " % (missedFrames))

        sys.stdout.flush()

        self.WaitForSavingFiles(dataSetName == None)
        self.SetProperty("Autosave Filename Suffix", prevSuffix)

        if fileName and len(fileName) > 0:
            self.SaveImage(image, fileName)

        return image

    def wait_for_saving_files(self, quiet=True):
        """
        Wait for the saving files to complete
        """

        t0 = self.GetTime()
        saveCrude = True if self.GetProperty("Autosave Crude Frames") == "On" else False
        saveRaw = True if self.GetProperty("Autosave Raw Frames") == "On" else False
        saveFrame = (
            True if self.GetProperty("Autosave Single Frames") == "On" else False
        )
        saveMovie = True if self.GetProperty("Autosave Movie") == "On" else False
        counting = (
            True
            if self.GetProperty("Image Processing - Mode") != "Integrating"
            else False
        )

        saveIntegratingFrames = saveFrame and (
            not counting or self.GetProperty("Autosave Integrating Frames") == "On"
        )
        saveCountingFrames = saveFrame and counting
        saveIntegratingMovie = saveMovie and not counting
        saveCountingMovie = saveMovie and counting

        saveFinal = True if self.GetProperty("Autosave Final Image") == "On" else False
        expMode = self.GetProperty("Exposure Mode")

        if expMode == "Dark" or expMode == "Gain":
            repeats = self.GetProperty("Remaining Number of Acquisitions")
            remaining = self.GetProperty("Remaining Number of Acquisitions")
            if remaining > 0:
                for i in range(repeats * 10):
                    remaining = self.GetProperty("Remaining Number of Acquisitions")
                    if remaining > 0:
                        sleep(1)
                    else:
                        break
        elif (
            saveCrude
            or saveRaw
            or saveIntegratingFrames
            or saveCountingFrames
            or saveIntegratingMovie
            or saveCountingMovie
            or saveFinal
        ):
            for i in range(1000):
                if self.GetProperty("Autosave Status") in ["Starting", "In Progress"]:
                    if not quiet:
                        sys.stdout.write(".")
                        sys.stdout.flush()
                    sleep(1)
                else:
                    if not quiet:
                        sys.stdout.write(
                            " \tgrab:%4.0fMB/s"
                            % self.GetProperty("Speed - Grabbing (MB/s)")
                        )
                        sys.stdout.write(
                            " proc:%4.0fMB/s"
                            % self.GetProperty("Speed - Processing (MB/s)")
                        )
                        sys.stdout.write(
                            " save:%4.0fMB/s"
                            % self.GetProperty("Speed - Writing (MB/s)")
                        )

                        if saveCrude:
                            sys.stdout.write(
                                " crude:%d"
                                % self.GetProperty("Autosave Crude Frames Written")
                            )
                        if saveRaw:
                            sys.stdout.write(
                                " raw:%d"
                                % self.GetProperty("Autosave Raw Frames Written")
                            )
                        if saveIntegratingFrames:
                            # sys.stdout.write(" frames:%d" %  self.GetProperty("Autosave Single Frames - Frames Written") )
                            sys.stdout.write(
                                " integrating frames:%d"
                                % self.GetProperty(
                                    "Autosave Integrated Single Frames Written"
                                )
                            )
                        if saveCountingFrames:
                            sys.stdout.write(
                                " counting frames:%d"
                                % self.GetProperty(
                                    "Autosave Counted Single Frames Written"
                                )
                            )
                        if saveIntegratingMovie:
                            sys.stdout.write(
                                " integrating movie:%d"
                                % self.GetProperty(
                                    "Autosave Integrated Movie Frames Written"
                                )
                            )
                        if saveCountingMovie:
                            sys.stdout.write(
                                " counting movie:%d"
                                % self.GetProperty(
                                    "Autosave Counted Movie Frames Written"
                                )
                            )
                        if saveFinal:
                            sys.stdout.write(
                                " final sum count:%d"
                                % self.GetProperty("Autosave Final Image - Sum Count")
                            )

                    break

        duration = self.GetTime() - t0
        if not quiet:
            log.info(f" {duration:.1f}s")
            sys.stdout.flush()

    @deprecated_argument("pixelFormat", alternative="pixel_format", since="5.2.1")
    @deprecated_argument("fileName", alternative="file_name", since="5.2.1")
    @deprecated_argument("textSize", alternative="text_size", since="5.2.1")
    def get_image(
        self,
        frame_type: Union[FrameType, str] = FrameType.SUMTOTAL,
        pixel_format: Union[PixelFormat, str] = PixelFormat.AUTO,
        attributes: Union[Attributes, str] = "auto",
        file_name: str = None,
        text_size: int = 0,
    ):
        """
        Get a single image and save it to disk if a file name is provided

        Parameters
        ----------
        frame_type : FrameType or str, optional
            The frame type of the image, by default FrameType.SUMTOTAL
        pixel_format : PixelFormat, optional
            The pixel format of the image, by default PixelFormat.AUTO
        file_name : str, optional
            The file name to save the image, by default None
        attributes : Attributes or "auto", optional
            The attributes of the image, by default "auto"
        text_size : int, optional
            The text size, by default 0
        """
        if isinstance(frame_type, str):
            frame_type = getattr(FrameType, frame_type.upper())
        if attributes == "auto":
            attributes = Attributes()

        self.StartAcquisition(1)

        if pixel_format == "float32":
            pixel_format = PixelFormat.FLOAT32

        elif pixel_format == "uint16":
            pixel_format = PixelFormat.UINT16

        histogram = Histogram()
        image = self.GetResult(frame_type, pixel_format, attributes, histogram)[0]

        if file_name and len(file_name) > 0:
            self.SaveImage(image, file_name, text_size)

        return image

    @deprecated_argument("frameRate", alternative="frame_rate", since="1.0.0")
    @disable_scan
    def take_dark_reference(self, frame_rate: float = 20, acquisitions: int = 20):
        """
        Take dark reference images. By default, the "Take Dark References" function will force the exposure time
        to be 1 second so acquisitions is equal to the number of seconds to take dark references.

        Parameters
        ----------
        frame_rate : float, optional
            The frame rate, by default 20 frames per second
        acquisitions : int, optional
            The number of seconds to take dark references.
        """

        sys.stdout.write("Taking dark references: ")
        sys.stdout.flush()

        prevExposureMode = self.GetProperty("Exposure Mode")
        prevExposureTime = self.GetProperty("Exposure Time (seconds)")

        self.SetProperty("Exposure Mode", "Dark")
        self.SetProperty("Frames Per Second", frame_rate)
        self.SetProperty("Exposure Time (seconds)", 1)
        self.StartAcquisition(acquisitions)

        while self.acquiring:
            time.sleep(1)

        self.SetProperty("Exposure Mode", prevExposureMode)
        self.SetProperty("Exposure Time (seconds)", prevExposureTime)

    @disable_scan
    @write_only
    def take_trial_gain_reference(
        self,
        frame_rate: float = 20,
        target_electrons_per_pixel: float = None,
        counting: bool = False,
    ) -> Tuple[float, int, float]:
        """Take a trial gain reference.

        This function will take a single gain reference image and return the number of electrons per pixel per second
        (eppixps) as well as if any pixels are close to saturation.

        Parameters
        ----------
        frame_rate : float, optional
            The frame rate, by default 20 frames per second

        Returns
        -------
        Tuple[float, int, float]
            A tuple containing exposure time, total acquisitions, and the
            number of electrons per pixel per second (eppixps).
        """
        if target_electrons_per_pixel is None:
            target_electrons_per_pixel = 16000 if not counting else 2000
        sys.stdout.write("Taking trial gain reference: ")
        sys.stdout.flush()

        prevExposureMode = self.GetProperty("Exposure Mode")
        prevExposureTime = self.GetProperty("Exposure Time (seconds)")

        if counting:
            self["Image Processing - Mode"] = "Counting"
            self["Reference - Counting Gain Target (e-/pix)"] = (
                2000
                if target_electrons_per_pixel is None
                else target_electrons_per_pixel
            )
        else:
            self["Image Processing - Mode"] = "Integrating"
            self["Reference - Integrating Gain Target (ADU/pix)"] = (
                16000
                if target_electrons_per_pixel is None
                else target_electrons_per_pixel
            )

        self.SetProperty("Exposure Mode", "Trial")
        self.SetProperty("Frames Per Second", frame_rate)
        self.SetProperty("Exposure Time (seconds)", 0)  # set to the frame rate.
        self["Autosave Final Image"] = "Off"

        self.StartAcquisition(40)  # just quickly take 40 frames.
        while self.acquiring:
            time.sleep(2)

        img, dtype, attr, _ = self.get_result(
            FrameType.SUMINTERMEDIATE, PixelFormat.UINT16
        )

        if counting:
            exposure_time = self["Reference - Counting Gain Exposure Time (seconds)"]
            total_acquisitions = self["Reference - Counting Gain Acquisitions"]
            num_el = np.max([attr.eppixpf * frame_rate, attr.eppixps])
            log.info(
                f"The number of electrons per pixel per second (eppixps): {num_el:.2f}"
            )
        else:
            exposure_time = self["Reference - Integrating Gain Exposure Time (seconds)"]
            total_acquisitions = self["Reference - Integrating Gain Acquisitions"]
            num_el = attr.imageMean * frame_rate
            log.info(f"The number of ADUs per pixel per second : {num_el:.2f}")

        self.SetProperty("Exposure Mode", prevExposureMode)
        self.SetProperty("Exposure Time (seconds)", prevExposureTime)

        num_el = np.max([attr.eppixpf * frame_rate, attr.eppixps])
        log.info(
            f"The number of electrons per pixel per second (eppixps): {num_el:.2f}"
        )

        if attr.saturation > 0.0001:  # Nothing should be saturated in a gain image.
            raise ValueError(
                "The trial gain reference image has pixels that are close to saturation. "
                "Please reduce the beam intensity or exposure time."
            )

        # recalculating to check...
        # total_acquisitions = int(
        # np.ceil(target_electrons_per_pixel / (exposure_time * num_el))
        # )
        if total_acquisitions == 1:
            total_acquisitions = 2

        return exposure_time, total_acquisitions, num_el

    @disable_scan
    @write_only
    def take_gain_reference(
        self,
        frame_rate: float,
        target_electrons_per_pixel: float = None,
        timeout: int = 600,
        counting: bool = False,
        num_acq: int = 0,
    ):
        """Take a gain reference.

        Note that this function will first call the ``take_trial_gain_reference`` function which returns the
        number of electrons per pixel per second (eppixps) as well as if any pixels are close to saturation.

        The total number of acquisitions is calculated based on the target eppixps.  If the time to acquire
        the target electrons per pixel is longer than the timeout, the function will raise an ValueError suggesting
        to increase the beam intensity, increase the timeout (or decrease the target electrons per pixel-->
        Not recommended).


        Parameters
        ----------
        frame_rate : float, optional
            The frame rate, by default 20 frames per second
        target_electrons_per_pixel : float, optional
            The target number of electrons per pixel, by default 16000 for integrating and 2000 for counting.
             A warning will be raised if the target_electrons_per_pixel is less than 1000.
        timeout : int, optional
            The timeout in seconds, by default 600. This will raise an error if the time to acquire
            is longer then timeout
        counting : bool, optional
            If True, the gain reference will be taken in counting mode, by default False.
            This is useful for cameras that support counting mode and can be used to take gain references
            with a lower noise level.
        num_acq: int, optional
            Force the number of acquisiton to this number, otherwise it will be automatically calculated.
        """
        if target_electrons_per_pixel is None and not counting:
            target_electrons_per_pixel = 16000
        elif target_electrons_per_pixel is None and counting:
            target_electrons_per_pixel = 2000

        exposure_time, num_acquisitions, _ = self.take_trial_gain_reference(
            frame_rate, target_electrons_per_pixel, counting
        )

        if num_acq != 0:
            num_acquisitions = num_acq

        log.info(
            f"Gain reference: {exposure_time:.2f} seconds, "
            f"total acquisitions: {num_acquisitions}, "
        )

        if exposure_time * num_acquisitions > timeout:
            raise ValueError(
                f"The time to acquire the target electrons per pixel ({exposure_time * num_acquisitions:.2f} seconds) "
                f"is longer than the timeout ({timeout} seconds). "
                "Please increase the beam intensity, increase the timeout, or decrease the target electrons per pixel."
            )

        prevExposureMode = self.GetProperty("Exposure Mode")
        prevExposureTime = self.GetProperty("Exposure Time (seconds)")

        self.SetProperty("Exposure Mode", "Gain")
        self.SetProperty("Frames Per Second", frame_rate)
        self.SetProperty("Exposure Time (seconds)", exposure_time)
        self.StartAcquisition(num_acquisitions)

        while self.acquiring:
            time.sleep(1)

        self.SetProperty("Exposure Mode", prevExposureMode)
        self.SetProperty("Exposure Time (seconds)", prevExposureTime)

        return

    def get_time(self):
        """
        Get the current time from the system clock
        """
        if sys.version_info[0] < 3:
            return time.clock()
        else:
            return time.perf_counter()

    def ensure_get_event_supported(self):
        """Ensure get_event related functions are only used on Windows platforms.

        Raises
        ------
        NotImplementedError
            If called on a non-Windows platform.
        """
        if not sys.platform.startswith("win"):
            raise NotImplementedError(
                "get_event functionality is only available on Windows platforms."
            )

    def enable_get_event(self):
        """
        Enable event retrieval from the server.

        Creates a Windows semaphore to handle event notifications and enables
        the getEventEnabled flag. This must be called before get_event() can be used.

        Returns
        -------
        bool
            True if event retrieval was successfully enabled, False otherwise.
        """
        self.ensure_get_event_supported()
        with self.eventMutex:
            command = self._addSingleCommand(self.ENABLE_GET_EVENT, None, None)
            response = self._sendCommand(command)

            if response != False:
                semaphoreName = self.__getParameters(response.acknowledge[0])[0]
                if semaphoreName is not None:
                    self.sdkEventSemaphore = win32event.CreateSemaphore(
                        None, 0, 999, semaphoreName
                    )
                else:
                    return False

                self.getEventEnabled = True
                return True
            else:
                return False

    def get_event(self):
        """
        Retrieve the next event from the server.

        Waits for an event signal on the semaphore and retrieves the event specification
        from the server. This method blocks until an event is signaled. If the client
        is not connected or event retrieval was not enabled via `enable_get_event()`,
        an empty list is returned instead of attempting to fetch an event.

        Returns
        -------
        list
            A list of 5 strings that represent the specification for 1 event with the following order:
            [event_type, name, value, lower_limit, upper_limit].
            * event_type can be "Property", "AllowedValues", or "Readonly".
              - "Property" means the event was triggered by a change in a property's value or its limits.
              - "AllowedValues" means the event was triggered by a change in the options of a property.
                Please use get_property_specifications after an "AllowedValues" event to get the updated specifications
                for the property that triggered the event.
              - "Readonly" means the event was triggered by a property changing between read-only and read-write.
            * name is the name of the property that triggered the event.
            * value is the new value of the property that triggered the event.
              It can also indicate if a property is now read-only ("1") or read-write ("0") for a "Readonly" event.
              For "AllowedValues" events, value may be an empty string.
            * lower_limit and upper_limit are the new limits of the property that triggered a "Property" event.
              If they are empty strings, then the limits did not change.
            If event retrieval is disabled or the client is disconnected, an empty list is returned.
        """
        self.ensure_get_event_supported()
        if self.sdkEventSemaphore is not None:
            win32event.WaitForSingleObject(self.sdkEventSemaphore, win32event.INFINITE)
        else:
            return []

        with self.eventMutex:
            if not self.connected or not self.getEventEnabled:
                return []

            command = self._addSingleCommand(self.GET_EVENT, None, None)
            response = self._sendCommand(command)

            eventSpec = []
            if response != False:
                values = self.__getParameters(response.acknowledge[0])
                if type(values) is list:
                    eventSpec.append(values[0])
                    eventSpec.append(values[1])
                    eventSpec.append(values[2])
                    eventSpec.append(values[3])
                    eventSpec.append(values[4])

            return eventSpec

    def disable_get_event(self):
        """
        Disable event retrieval from the server.

        Releases and closes the Windows semaphore used for event notification,
        and disables the getEventEnabled flag. After calling this, get_event()
        will no longer function.

        Returns
        -------
        bool
            True if event retrieval was successfully disabled, False otherwise.
        """
        self.ensure_get_event_supported()
        with self.eventMutex:
            command = self._addSingleCommand(self.DISABLE_GET_EVENT, None, None)
            response = self._sendCommand(command)

            if response != False:
                if self.sdkEventSemaphore is not None:
                    win32event.ReleaseSemaphore(self.sdkEventSemaphore, 1)
                    win32api.CloseHandle(self.sdkEventSemaphore)
                    self.sdkEventSemaphore = None
                self.getEventEnabled = False
                return True
            else:
                return False

    def is_get_event_enabled(self):
        """
        Check if event retrieval from the server is currently enabled.

        Returns
        -------
        bool
            True if event retrieval is enabled, False otherwise.
        """
        self.ensure_get_event_supported()
        with self.eventMutex:
            return self.getEventEnabled

    def get_progress(self):
        """
        Retrieve the current progress of an ongoing acquisition from the server.

        Returns
        -------
        tuple
            A tuple containing:
            - progressFraction (float): The progress percentage of the ongoing acquisition.
            - progressIndex (int): The current index of the ongoing acquisition.
        """
        command = self._addSingleCommand(self.GET_PROGRESS, None, None)
        response = self._sendCommand(command)

        progressFraction = 0.0
        progressIndex = 0
        if response != False:
            values = self.__getParameters(response.acknowledge[0])
            if type(values) is list:
                progressFraction = values[0]
                progressIndex = values[1]

        return progressFraction, progressIndex

    # private methods

    def __del__(self):
        if self.connected:
            self.disconnect()

    def SelectImageTransferMode(self):
        if not self.read_only and (
            self.host == "localhost" or self.host == "127.0.0.1"
        ):
            self.tcp_no_delay = 0  # on loopback interface, nodelay causes delay

            if self.usingMmf:
                self.mmf = mmap.mmap(0, MMF_DATA_BUFFER_SIZE, "ImageFileMappingObject")
                self.mmf[0] = True
        else:
            self.usingMmf = False  # Disabled MMF if connected remotely
            self.tcp_no_delay = 1

    # get multiple parameters from a single acknowledge packet
    def __getParameters(self, single_acknowledge=None):
        output = []
        if single_acknowledge is None:
            return output
        if single_acknowledge.error == True:
            return output
        for one_parameter in single_acknowledge.parameter:
            if one_parameter.type == pb.AnyParameter.P_BOOL:
                output.append(one_parameter.p_bool)
            elif one_parameter.type == pb.AnyParameter.P_STRING:
                output.append(one_parameter.p_string)
            elif one_parameter.type == pb.AnyParameter.P_INT:
                output.append(one_parameter.p_int)
            elif one_parameter.type == pb.AnyParameter.P_FLOAT:
                output.append(one_parameter.p_float)
        return output

    # get strings from a single command response
    def __getStrings(self, command_id=None, param=None):
        if command_id is None:
            return False
        command = self._addSingleCommand(command_id, param)
        response = self._sendCommand(command)
        if response != False:
            return self.__getParameters(response.acknowledge[0])
        else:
            return False

    # add a new command (with optional label and parameter)
    def _addSingleCommand(self, command_id=None, label=None, params=None):
        if command_id is None:
            return False
        command = pb.DEPacket()  # create the command packet
        command.type = pb.DEPacket.P_COMMAND
        singlecommand1 = command.command.add()  # add the first single command
        singlecommand1.command_id = command_id + self.commandVersion * 100
        if not label is None:
            str_param = command.command[0].parameter.add()
            str_param.type = pb.AnyParameter.P_STRING
            str_param.p_string = label
            str_param.name = "label"

        if not params is None:
            for param in params:
                if isinstance(param, bool):
                    bool_param = command.command[0].parameter.add()
                    bool_param.type = pb.AnyParameter.P_BOOL
                    bool_param.p_bool = bool(param)
                    bool_param.name = "val"
                elif isinstance(param, int) or isinstance(param, np.int32):
                    int_param = command.command[0].parameter.add()
                    int_param.type = pb.AnyParameter.P_INT
                    int_param.p_int = int(param)
                    int_param.name = "val"
                elif isinstance(param, float):
                    float_param = command.command[0].parameter.add()
                    float_param.type = pb.AnyParameter.P_FLOAT
                    float_param.p_float = param
                    float_param.name = "val"
                else:
                    str_param = command.command[0].parameter.add()
                    str_param.type = pb.AnyParameter.P_STRING
                    str_param.p_string = str(param)
                    str_param.name = "val"
        return command

    # send single command and get a response, if error occurred, return False
    def _sendCommand(self, command: pb.DEPacket = None):
        step_time = self.GetTime()

        if command is None:
            return False

        if len(command.camera_name) == 0:
            command.camera_name = (
                self.camera
            )  # append the current camera name if necessary

        try:
            packet = struct.pack("I", command.ByteSize()) + command.SerializeToString()
            # sendall() loops internally until every byte is delivered (or raises).
            # send() can return a short count on a non-blocking/timeout socket —
            # that leaves _recv_exact on the server waiting for the rest of the
            # message while this side waits for the reply: a deadlock.
            self.socket.sendall(packet)
        except socket.error as e:
            log.error("Error sending command: %s", e)
            return False

        if logLevel == logging.DEBUG:
            lapsed = (self.GetTime() - step_time) * 1000
            log.debug(" Send Time: %.1f ms", lapsed)
            step_time = self.GetTime()

        try:
            return self.__ReceiveResponseForCommand(command)
        except ConnectionResetError as e:
            # Server closed the connection mid-reply (e.g. it crashed or dropped
            # the client).  Return False so callers' existing  `if response != False`
            # guards work correctly, rather than propagating an unexpected exception.
            log.error("Connection reset while waiting for response: %s", e)
            return False

    def __ReceiveResponseForCommand(self, command):
        step_time = self.GetTime()

        recvbyteSizeString = self._recvFromSocket(
            self.socket, 4
        )  # get the first 4 byte

        if len(recvbyteSizeString) == 4:
            recvbyteSize = struct.unpack("I", recvbyteSizeString)  # interpret as size
            log.debug("-- recvbyteSize: " + str(recvbyteSize))
            received_string = self._recvFromSocket(
                self.socket, recvbyteSize[0]
            )  # get the rest
            if logLevel == logging.DEBUG:
                lapsed = (self.GetTime() - step_time) * 1000
                log.debug(" Recv Time: %.1f ms, %d bytes", lapsed, recvbyteSize[0])
                step_time = self.GetTime()

            Acknowledge_return = pb.DEPacket()
            Acknowledge_return.ParseFromString(received_string)  # parse the byte string
            if logLevel == logging.DEBUG:
                lapsed = (self.GetTime() - step_time) * 1000
                log.debug("Parse Time: %.1f ms", lapsed)
                step_time = self.GetTime()

            if (
                Acknowledge_return.type == pb.DEPacket.P_ACKNOWLEDGE
            ):  # has to be an acknowledge packet
                if len(command.command) <= len(Acknowledge_return.acknowledge):
                    error = False
                    for one_ack in Acknowledge_return.acknowledge:
                        error = error or one_ack.error
                    if error:
                        message = Acknowledge_return.acknowledge[0].error_message
                        if logLevel == logging.DEBUG:
                            log.error(
                                "Server returned error for request :\n"
                                + str(command)
                                + "\n"
                                + "Response :\n"
                                + str(message)
                            )
                        elif not message.startswith("Unknown property"):
                            log.error(message)
                    else:
                        if logLevel == logging.DEBUG:
                            lapsed = (self.GetTime() - step_time) * 1000
                            log.debug("  Ack Time: %.1f ms", lapsed)
                            step_time = self.GetTime()
                        return Acknowledge_return
                else:
                    log.error(
                        "len(command.command):%d != len(Acknowledge_return.acknowledge):%d",
                        len(command.command),
                        len(Acknowledge_return.acknowledge),
                    )
            else:
                log.error("Response from server is not ACK")
        else:
            log.error(
                "Server response is %d bytes, shorter than mimumum of 4 bytes",
                len(recvbyteSizeString),
            )

        return False

    def _recvFromSocket(self, sock, bytes):
        timeout = self.exposureTime * 10 + 30
        startTime = self.GetTime()
        self.socket.settimeout(timeout)

        buffer = b""

        total_len = len(buffer)
        upper_lim = 4096 * 4096 * 12  # 4096 #1024*256
        while total_len < bytes:
            bytes_left = bytes - total_len
            if bytes_left < upper_lim:
                packet_size = bytes_left
            else:
                packet_size = upper_lim
            loopTime = self.GetTime()
            try:
                chunk = sock.recv(packet_size)
                if not chunk:
                    # recv() returns b'' when the remote end has closed the
                    # connection.  Without this check the loop would spin
                    # forever because b'' never raises an exception and never
                    # advances total_len — the primary hang on macOS / Py 3.11+.
                    raise ConnectionResetError(
                        f"Server closed the connection after {total_len} "
                        f"of {bytes} expected bytes"
                    )
                buffer += chunk

            except socket.timeout:
                log.debug(
                    " __recvFromSocket : timeout in trying to receive %d bytes in %.1f ms",
                    bytes,
                    (self.GetTime() - loopTime) * 1000,
                )
                if self.GetTime() - startTime > timeout:
                    log.error(" __recvFromSocket: max timeout %d seconds", timeout)
                    break
                else:
                    pass  # continue further
            except socket.error as e:
                raise ConnectionResetError(f"Error receiving {bytes} bytes: {e}") from e
            total_len = len(buffer)

        totalTimeMs = (self.GetTime() - startTime) * 1000
        Gbps = total_len * 8 / (totalTimeMs / 1000) / 1024 / 1024 / 1024
        log.debug(
            " __recvFromSocket :received %d of %d bytes in total in %.1f ms, %.1f Gbps",
            total_len,
            bytes,
            totalTimeMs,
            Gbps,
        )

        return buffer

    def __sendToSocket(self, sock, buffer, bytes):
        """Send all of *buffer*, or raise.

        ``socket.send`` may accept only part of a buffer (routinely on macOS's loopback once
        the socket has a timeout), so the return value must be honoured: dropping the rest
        left the server waiting for bytes that never came, and every later command on the
        connection hung. ``sendall`` loops until every byte is sent and raises
        ``socket.timeout`` if the server stops reading for *timeout* seconds.
        """
        timeout = self.exposureTime * 10 + 30
        self.socket.settimeout(timeout)
        sock.sendall(buffer)
        return buffer

    def __saveText(self, image, fileName, textSize):
        text = open(self.debugImagesFolder + fileName + ".txt", "w+")
        line = "%s: [%d x %d]\n" % (fileName, image.shape[1], image.shape[0])
        text.write(line)
        for i in range(min(image.shape[0], textSize)):
            for j in range(min(image.shape[1], textSize)):
                text.write("%8.3f\t" % image[i][j])

            if image.shape[1] > textSize:
                text.write(" ...\n")
            else:
                text.write("\n")

        if image.shape[0] > textSize:
            text.write("...\n")
        else:
            text.write("\n")

    def ParseChangedProperties(self, changedProperties, response):
        value = self.__getParameters(response.acknowledge[0])[0]

        props = value.split("|")

        try:
            for prop in props:
                p = prop.split(":")

                if len(p) == 2:
                    changedProperties[p[0]] = p[1]
        except Exception as e:
            log.error("Parse changed properties failed." + e.Message)

        return changedProperties

    # renamed methods to follow python standards
    GetServerVersion = get_server_version
    Connect = connect
    Disconnect = disconnect
    ListCameras = list_cameras
    GetCurrentCamera = get_current_camera
    SetCurrentCamera = set_current_camera
    ListProperties = list_properties
    GetPropertySpec = get_property_spec
    GetPropertySpecifications = get_property_specifications
    # PropertyValidValues = property_valid_values
    GetProperty = get_property
    SetProperty = set_property
    SetPropertyAndGetChangedProperties = set_property_and_get_changed_properties
    GetRegister = get_register
    SetRegister = set_register
    ListRegisters = list_registers
    setEngMode = set_engineering_mode
    SetHWROI = set_hw_roi
    SetHWROIAndGetChangedProperties = set_hw_roi_and_get_changed_properties
    SetSWROI = set_sw_roi
    SetSWROIAndGetChangedProperties = set_sw_roi_and_get_changed_properties
    StartAcquisition = start_acquisition
    StopAcquisition = stop_acquisition
    GetResult = get_result
    SetVirtualMask = set_virtual_mask
    GetMovieBufferInfo = get_movie_buffer_info
    GetMovieBuffer = get_movie_buffer
    GetVirtualImageInfo = get_virtual_image_buffer_info
    GetVirtualImage = get_virtual_image_buffer
    SaveImage = save_image
    PrintServerInfo = print_server_info
    PrintAcqInfo = print_acquisition_info
    PrintSavingInfo = print_saving_info
    Grab = grab
    WaitForSavingFiles = wait_for_saving_files
    GetImage = get_image
    TakeDarkReference = take_dark_reference
    GetTime = get_time
    EnableGetEvent = enable_get_event
    GetEvent = get_event
    DisableGetEvent = disable_get_event
    IsGetEventEnabled = is_get_event_enabled
    GetProgress = get_progress

    # method setProperty was renamed to SetProperty. please use SetProperty
    setProperty = SetProperty
    getProperty = GetProperty

    # private members
    width = 0
    height = 0
    mmf = 0
    usingMmf = True
    tcp_no_delay = 0
    debugImagesFolder = "D:\\DebugImages\\"
    connected = False
    camera = ""
    refreshProperties = True
    exposureTime = 1
    host = 0
    port = 0
    read_only = False
    sdkEventSemaphore = None
    getEventEnabled = False
    eventMutex = threading.Lock()

    # command lists
    LIST_CAMERAS = 0
    LIST_PROPERTIES = 1
    GET_ALLOWABLE_VALUES_DEPRECATED = 2
    GET_PROPERTY = 3
    SET_PROPERTY = 4
    GET_IMAGE_16U = 5
    GET_IMAGE_32F = 10
    STOP_ACQUISITION = 11
    GET_EVENT = 12
    GET_RESULT = 14
    START_ACQUISITION = 15
    SET_HW_ROI = 16
    SET_SW_ROI = 17
    GET_MOVIE_BUFFER_INFO = 18
    GET_MOVIE_BUFFER = 19
    SET_PROPERTY_AND_GET_CHANGED_PROPERTIES = 20
    SET_HW_ROI_AND_GET_CHANGED_PROPERTIES = 21
    SET_SW_ROI_AND_GET_CHANGED_PROPERTIES = 22
    SET_VIRTUAL_MASK = 23
    SAVE_FINAL_AFTER_ACQ = 24
    SET_ENG_MODE = 25
    SET_ENG_MODE_GET_CHANGED_PROPERTIES = 26
    SET_SCAN_SIZE = 27
    SET_SCAN_ROI = 28
    SET_SCAN_SIZE_AND_GET_CHANGED_PROPERTIES = 29
    SET_SCAN_ROI__AND_GET_CHANGED_PROPERTIES = 30
    SET_CLIENT_READ_ONLY_DEPRECATED = 31
    SET_SCAN_XY_ARRAY = 32
    SET_ADAPTIVE_ROI = 33
    SET_ADAPTIVE_ROI_AND_GET_CHANGED_PROPERTIES = 34
    GET_PROPERTY_SPECIFICATIONS = 35
    ENABLE_GET_EVENT = 36
    DISABLE_GET_EVENT = 37
    GET_REGISTER = 38
    SET_REGISTER = 39
    LIST_REGISTERS = 40
    GET_VIRTUAL_IMAGE_INFO = 41
    GET_VIRTUAL_IMAGE = 42
    GET_CLIENT_READ_ONLY = 43
    GET_GPU_FRAMES = 44
    GET_PROGRESS = 45


MMF_DATA_HEADER_SIZE = 24
MMF_IMAGE_BUFFER_SIZE = 8192 * 16384 * 4
MMF_DATA_BUFFER_SIZE = MMF_IMAGE_BUFFER_SIZE + MMF_DATA_HEADER_SIZE
