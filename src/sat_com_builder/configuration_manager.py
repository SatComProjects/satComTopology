import warnings
from abc import ABC, abstractmethod

import yaml

from sat_com_application.event_bus.bus import EventBus
from sat_com_application.event_bus.factories import EventFactories
from sat_com_application.simulation_manager import (
    SimulationManager,
    get_object_by_object_id,
)
from sat_com_application.time_managers import SimulationTimeManager
from sat_com_builder import (
    GROUND_STATION_TYPES_STR,
    POINT_OF_PRESENCE_TYPES_STR,
    USER_TERMINAL_TYPES_STR,
)
from sat_com_builder.factories import TopologyObjectFactories
from sat_com_builder.ground_objects.generate_ground_stations import (
    generate_ground_stations_from_ground_objects,
)
from sat_com_builder.ground_objects.generate_point_of_presences import (
    generate_point_of_presences_from_ground_objects,
)
from sat_com_builder.ground_objects.generate_user_terminals import (
    generate_user_terminals_from_ground_objects,
)
from sat_com_builder.ground_objects.utils import generate_ground_object_from_file
from sat_com_builder.models import (
    SimulationProperty,
    GroundObjectProperty,
    GroundObjectData,
)
from sat_com_builder.utils import parse_date
from sat_com_connectivity.ground_object_to_space_connectivity.ground_connection_strategy_registry import (
    GROUND_TO_SPACE_CONNECTION_STRATEGY_REGISTRY,
)
from sat_com_connectivity.inter_satellite_link_connectivity.addressing_plans import (
    WalkerStaticAddressingPlan,
    SSODawnDuskStaticAddressingPlan,
    AvailableAddressingPlans,
)
from sat_com_connectivity.inter_satellite_link_connectivity.strategies import (
    IntraShellStaticConnectivity,
    InterShellSSOPriorityConnectivity,
)
from sat_com_constellation.models import (
    WalkerStarConstellation,
    WalkerDeltaConstellation,
    DawnDuskSunSynchronousOrbitConstellation,
)
from sat_com_model.exceptions import (
    DistanceModelUndefinedError,
    InvalidGroundObjectTypeError,
)
from sat_com_model.models import (
    Simulation,
    GroundObjectDomain,
    DawnDuskSSOShell,
    WalkerShell,
    SatelliteConfiguration,
)
from sat_com_trajectopy.distance_models import (
    GeopyDistanceModel,
    SkLearningDistanceModel,
)
from sat_com_trajectopy.satellites.generate_satellite import (
    generate_satellites_from_walker_constellation,
)


class ConfigurationManager(ABC):

    @abstractmethod
    def load_simulation(self) -> SimulationManager:
        pass


class BaseConfigurationManager(ConfigurationManager):

    def __init__(
        self,
        simulation_property: SimulationProperty,
        event_bus: EventBus = None,
        event_factories: EventFactories = None,
        topology_object_factories: TopologyObjectFactories = None,
    ):
        self.simulation_property = simulation_property

        self.event_factories = event_factories

        self.topology_object_factories = (
            topology_object_factories or TopologyObjectFactories()
        )

        self.event_bus = event_bus

    def __save_property_inside_simulation_manager(
        self, simulation_manager: SimulationManager
    ):
        simulation_manager.configuration.update(
            properties=self.simulation_property.model_dump(
                mode="json", exclude_none=True
            )
        )

    def __load_inter_satellite_addressing_plans_configuration(
        self, simulation_manager: SimulationManager
    ):
        """
        Load Inter Satellite Links configuration. It will generate inter satellite links based on the
        satellite configuration previously loaded.
        :param simulation_manager:
        :return:
        """

        optical_link_model = self.simulation_property.optical_inter_satellite_link_model

        for shell in simulation_manager.get_walker_shells():
            static_link_addressing_plan = AvailableAddressingPlans.from_string(
                shell.static_addressing_plan
            ).build(walker_shell=shell, optical_link_model=optical_link_model)

            simulation_manager.shell_addressing_plans.append(
                (shell, static_link_addressing_plan)
            )

        for sso_shell in simulation_manager.get_sso_shells():
            static_sso_shell_addressing_plan = AvailableAddressingPlans.from_string(
                sso_shell.static_addressing_plan
            ).build(sso_shell=sso_shell, optical_link_model=optical_link_model)

            simulation_manager.shell_addressing_plans.append(
                (sso_shell, static_sso_shell_addressing_plan)
            )

    def __load_inter_satellite_links_configuration(
        self, simulation_manager: SimulationManager
    ):
        isl_connection_strategy = (
            self.simulation_property.inter_satellite_link_connection_strategy
        )

        if isl_connection_strategy == IntraShellStaticConnectivity.type:
            strategy = IntraShellStaticConnectivity(
                satellites=simulation_manager.get_satellites(),
                shell_and_plans=simulation_manager.shell_addressing_plans,
                state_cache=simulation_manager.satellite_state_cache,
            )

        elif isl_connection_strategy == InterShellSSOPriorityConnectivity.type:
            strategy = InterShellSSOPriorityConnectivity(
                satellites=simulation_manager.get_satellites(),
                shell_and_plans=simulation_manager.shell_addressing_plans,
                state_cache=simulation_manager.satellite_state_cache,
            )
        else:
            raise ValueError(
                f"Unknown inter-satellite connection strategy: {isl_connection_strategy}"
            )

        simulation_manager.inter_satellite_link_connection_strategy = strategy

        simulation_manager.update_inter_satellite_links()

    def __load_static_ground_to_ground_link_configuration(
        self, simulation_manager: SimulationManager
    ):
        """
        Load ground to ground links configuration. It will generate ground to ground links based on the
        ground object configuration previously loaded.
        :param simulation_manager:
        :return:
        """

        for (
            ground_connectivity
        ) in self.simulation_property.ground_connectivity_properties:
            for link in ground_connectivity.links:
                source_domain, source_object_id = link[0][0], link[0][1]
                destination_domain, destination_object_id = link[1][0], link[1][1]

                object_source = get_object_by_object_id(
                    object_id=source_object_id,
                    topology_objects=simulation_manager.get_all_ground_objects(),
                    domain=source_domain,
                )

                object_destination = get_object_by_object_id(
                    object_id=destination_object_id,
                    topology_objects=simulation_manager.get_all_ground_objects(),
                    domain=destination_domain,
                )

                simulation_manager.create_and_add_ground_object_link_connection(
                    object_source, object_destination
                )

    def __load_satellite_to_ground_link_configuration(
        self, simulation_manager: SimulationManager
    ):
        """
        Load ground station links configuration. It will generate ground station link based on their position and the
        in range satellites.
        :param simulation_manager:
        :return:
        """

        if not self.simulation_property.disable_ground_station_link_preload:
            simulation_manager.update_ground_station_links()
            simulation_manager.update_user_terminal_links()

    @staticmethod
    def __read_ground_object_data(
        ground_object: GroundObjectProperty,
    ) -> list[GroundObjectData]:
        """
        Collect the ground object data of a domain: the data file first, then the inline ground objects.
        """
        ground_object_data = []
        if ground_object.data_file is not None:
            ground_object_data.extend(
                generate_ground_object_from_file(ground_object.data_file)
            )
        if ground_object.ground_objects is not None:
            ground_object_data.extend(ground_object.ground_objects)
        return ground_object_data

    def __load_ground_object_configuration(self, simulation_manager: SimulationManager):
        """
        Load the simulation related to the ground stations
        :param simulation_manager: Simulation Manager
        :return:
        """

        for ground_object in self.simulation_property.ground_objects_properties:

            if ground_object.connectivity_properties.shells_whitelist is not None:
                shell_identifiers = [
                    shell.identifier for shell in simulation_manager.get_shells()
                ]
                for (
                    shell_whitelisted_id
                ) in ground_object.connectivity_properties.shells_whitelist:
                    if shell_whitelisted_id not in shell_identifiers:
                        warnings.warn(
                            f"Whitelisted shell: {shell_whitelisted_id} not present yet in the simulation shells.\n"
                            "Current shell identifiers in the simulation: "
                            + str(shell_identifiers)
                        )

            ground_object_domain = GroundObjectDomain(
                identifier=ground_object.identifier,
                type=ground_object.type,
                elevation_above_horizon=ground_object.connectivity_properties.elevation_above_horizon,
                maximum_satellite_range_distance=ground_object.connectivity_properties.maximum_satellite_range_distance,
                maximum_satellite_connected_count=ground_object.connectivity_properties.maximum_satellite_connected_count,
                shells_whitelist=ground_object.connectivity_properties.shells_whitelist,
                maximum_connected_satellites=ground_object.connectivity_properties.maximum_connected_satellites,
                ground_to_space_connections_strategy=ground_object.connectivity_properties.ground_to_space_connections_strategy,
            )

            ground_connection_strategy = (
                ground_object_domain.ground_to_space_connections_strategy
            )

            GROUND_TO_SPACE_CONNECTION_STRATEGY_REGISTRY.get(
                ground_connection_strategy, None
            )

            simulation_manager.add_ground_object_domain(
                ground_object_domain=ground_object_domain
            )

            ground_object_data = self.__read_ground_object_data(ground_object)

            if ground_object.type in GROUND_STATION_TYPES_STR:
                ground_stations = generate_ground_stations_from_ground_objects(
                    ground_objects=ground_object_data,
                    ground_object_domain=ground_object_domain,
                    factory=self.topology_object_factories.ground_station_factory,
                )

                simulation_manager.add_all_ground_stations(ground_stations)

            elif ground_object.type in USER_TERMINAL_TYPES_STR:

                user_terminals = generate_user_terminals_from_ground_objects(
                    ground_objects=ground_object_data,
                    ground_object_domain=ground_object_domain,
                    factory=self.topology_object_factories.user_terminal_factory,
                )
                simulation_manager.add_all_user_terminals(user_terminals)

            elif ground_object.type in POINT_OF_PRESENCE_TYPES_STR:
                point_of_presences = generate_point_of_presences_from_ground_objects(
                    ground_objects=ground_object_data,
                    ground_object_domain=ground_object_domain,
                    factory=self.topology_object_factories.point_of_presence_factory,
                )
                simulation_manager.add_all_point_of_presences(point_of_presences)

            else:
                raise InvalidGroundObjectTypeError(
                    "Invalid ground object type: " + str(ground_object.type)
                )

    def __load_sso_configuration(self, simulation_manager: SimulationManager):
        """
        Load the simulation related to the satellites with sun synchronous orbit constellation.
        :param simulation_manager:
        :return:
        """
        movement_model = self.simulation_property.movement_model

        for sso_shell in self.simulation_property.dawn_dusk_sso_shells:
            if sso_shell.constellation_property.epoch is None:
                sso_shell.constellation_property.epoch = (
                    simulation_manager.time_manager.current_time
                )

            sun_synchronous_orbit = DawnDuskSunSynchronousOrbitConstellation(
                sun_synchronous_orbit_constellation_property=sso_shell.constellation_property,
            )

            sso_shell = DawnDuskSSOShell(
                satellite_configuration=SatelliteConfiguration(
                    **sso_shell.satellite_property.model_dump()
                ),
                **sso_shell.constellation_property.model_dump(),
                **sso_shell.model_dump(),
            )

            simulation_manager.add_sso_shell(sso_shell)

            if movement_model == "pyorbital":
                satellites = generate_satellites_from_walker_constellation(
                    constellation=sun_synchronous_orbit,
                    timer_manager=simulation_manager.time_manager,
                    shell=sso_shell,
                    satellite_factory=self.topology_object_factories.satellite_factory,
                )
            else:
                raise ValueError("Invalid movement model: " + str(movement_model))

            simulation_manager.add_all_satellites(satellites)

    def __load_walker_configuration(self, simulation_manager: SimulationManager):
        """
        Load the simulation related to the satellites with walker constellation.
        :param simulation_manager:
        :return:
        """
        movement_model = self.simulation_property.movement_model

        if len(self.simulation_property.walker_shells) == 0:
            print("No shell detected")
            return

        for shell in self.simulation_property.walker_shells:
            if shell.constellation_property.epoch is None:
                shell.constellation_property.epoch = (
                    simulation_manager.time_manager.current_time
                )

            if shell.type == "star":
                shell_constellation = WalkerStarConstellation(
                    walker_constellation_property=shell.constellation_property
                )
            elif shell.type == "delta":
                shell_constellation = WalkerDeltaConstellation(
                    walker_constellation_property=shell.constellation_property
                )
            else:
                raise ValueError("Walker constellation type not found: " + shell.type)

            # A numerical design may change P, Q, inclination, mean motion and
            # phasing.  The shell must describe the constellation that was
            # actually generated, not the raw configuration values.
            constellation_property = shell.constellation_property.model_copy(
                update={
                    "amount_of_orbit_plane": (
                        shell_constellation.amount_of_orbit_plane
                    ),
                    "amount_of_satellite_per_orbit_plane": (
                        shell_constellation.amount_of_satellite_per_orbit_plane
                    ),
                    "inclination": shell_constellation.inclination,
                    "mean_revolution_per_day": (
                        shell_constellation.mean_revolution_per_day
                    ),
                    "phasing_factor": shell_constellation.phasing_factor,
                }
            )
            walker_shell = WalkerShell(
                satellite_configuration=SatelliteConfiguration(
                    **shell.satellite_property.model_dump()
                ),
                **constellation_property.model_dump(),
                **shell.orbital_connectivity_property.model_dump(),
                **shell.model_dump(exclude={"constellation_property"}),
            )

            simulation_manager.add_walker_shell(walker_shell)

            if movement_model == "pyorbital":
                satellites = generate_satellites_from_walker_constellation(
                    constellation=shell_constellation,
                    timer_manager=simulation_manager.time_manager,
                    shell=walker_shell,
                    satellite_factory=self.topology_object_factories.satellite_factory,
                )
            else:
                raise ValueError("Invalid movement model: " + str(movement_model))

            simulation_manager.add_all_satellites(satellites)

    def __load_satellite_configuration(self, simulation_manager: SimulationManager):
        """
        Load the simulation related to the satellites
        :param simulation_manager:
        :return:
        """

        self.__load_walker_configuration(simulation_manager=simulation_manager)

        self.__load_sso_configuration(simulation_manager=simulation_manager)

    def __load_time_manager(self, simulation_manager: SimulationManager):

        plain_start_date = self.simulation_property.start_date

        plain_end_date = self.simulation_property.end_date

        start_date = parse_date(plain_start_date)
        end_date = parse_date(plain_end_date)

        time_manager = SimulationTimeManager(start_date=start_date, end_date=end_date)

        simulation_manager.set_time_manager(time_manager=time_manager)

    def __create_and_load_simulation(self) -> Simulation:
        """
        Construct the Simulation object.
        Setup Distance Models
        :return:
        """
        simulation = Simulation()
        simulation.simulation_name = self.simulation_property.simulation_name

        distance_model = self.simulation_property.distance_model
        if distance_model is not None:
            if distance_model == "geopy":
                geopy_distance_model = GeopyDistanceModel()
                simulation.set_distance_model(distance_model=geopy_distance_model)

            elif distance_model == "sklearn":
                sklearn_distance_model = SkLearningDistanceModel()
                simulation.set_distance_model(distance_model=sklearn_distance_model)

            else:
                raise DistanceModelUndefinedError()

        return simulation

    def load_simulation(self, print_timings: bool = False) -> SimulationManager:
        """
        Build the simulation from the configuration.
        :param print_timings: print the duration of every loading stage. The
            durations are always available afterwards in `self.load_timings`
            (stage name -> seconds).
        :return: the SimulationManager of the loaded simulation
        """
        import time

        self.load_timings: dict[str, float] = {}

        def timed_step(name: str, func):
            start = time.perf_counter()
            result = func()
            self.load_timings[name] = time.perf_counter() - start
            if print_timings:
                print(f"{name:<55} | {self.load_timings[name]:.4f} s")
            return result

        simulation = timed_step(
            "__create_and_load_simulation",
            lambda: self.__create_and_load_simulation(),
        )

        simulation_manager = timed_step(
            "SimulationManager init",
            lambda: SimulationManager(
                simulation=simulation,
                event_bus=self.event_bus,
                event_factories=self.event_factories,
            ),
        )

        timed_step(
            "__save_property_inside_simulation_manager",
            lambda: self.__save_property_inside_simulation_manager(simulation_manager),
        )

        timed_step(
            "__load_time_manager",
            lambda: self.__load_time_manager(simulation_manager=simulation_manager),
        )

        timed_step(
            "__load_satellite_configuration",
            lambda: self.__load_satellite_configuration(
                simulation_manager=simulation_manager
            ),
        )

        timed_step(
            "__load_ground_object_configuration",
            lambda: self.__load_ground_object_configuration(
                simulation_manager=simulation_manager
            ),
        )

        timed_step(
            "__load_inter_satellite_addressing_plans_configuration",
            lambda: self.__load_inter_satellite_addressing_plans_configuration(
                simulation_manager=simulation_manager
            ),
        )

        timed_step(
            "__load_inter_satellite_links_configuration",
            lambda: self.__load_inter_satellite_links_configuration(
                simulation_manager=simulation_manager
            ),
        )

        timed_step(
            "__load_satellite_to_ground_link_configuration",
            lambda: self.__load_satellite_to_ground_link_configuration(
                simulation_manager=simulation_manager
            ),
        )

        timed_step(
            "__load_static_ground_to_ground_link_configuration",
            lambda: self.__load_static_ground_to_ground_link_configuration(
                simulation_manager=simulation_manager
            ),
        )

        return simulation_manager


class EmptyConfigurationManager(BaseConfigurationManager):
    """
    This class can be used to generate an empty simulation.
    """

    simulation_name: str

    def __init__(
        self,
        simulation_property: SimulationProperty = None,
        simulation_name: str = "EmptySimulation",
    ):
        super().__init__(simulation_property)
        self.simulation_name = simulation_name
        if simulation_property is None:
            self.simulation_property = SimulationProperty()

    def load_simulation(self) -> SimulationManager:
        simulation = Simulation()
        simulation.simulation_name = self.simulation_name
        simulation_manager = SimulationManager(simulation=simulation)
        return simulation_manager


class YamlConfigurationManager(BaseConfigurationManager):
    """
    This class create a simulation from a Yaml configuration
    """

    configuration_path: str

    def __init__(
        self,
        configuration_path: str,
        event_bus: EventBus = None,
        event_factories: EventFactories = None,
        topology_object_factories: TopologyObjectFactories = None,
    ):
        with open(configuration_path, "r") as file:
            plain_configuration = yaml.safe_load(file)
        self.configuration_path = configuration_path
        super().__init__(
            SimulationProperty(**plain_configuration),
            event_bus=event_bus,
            event_factories=event_factories,
            topology_object_factories=topology_object_factories,
        )
