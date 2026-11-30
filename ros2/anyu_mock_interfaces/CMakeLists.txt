cmake_minimum_required(VERSION 3.8)
project(anyu_mock_interfaces)

find_package(ament_cmake REQUIRED)
find_package(action_msgs REQUIRED)
find_package(rosidl_default_generators REQUIRED)

rosidl_generate_interfaces(anyu_mock_interfaces
  "action/RunSkill.action"
  "srv/QueryState.srv"
  "srv/Observe.srv"
  DEPENDENCIES action_msgs
)
ament_export_dependencies(rosidl_default_runtime)
ament_package()
